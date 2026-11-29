#!/usr/bin/env python
"""Adversarial runtime probes against a live PulseRoom stack.

Usage:
    python scripts/runtime_security_probe.py --url http://127.0.0.1:8010 --url2 http://127.0.0.1:8011
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:8010")
    p.add_argument("--url2", default="http://127.0.0.1:8011")
    return p.parse_args()


def main():
    try:
        import httpx
    except ImportError:
        print("Install httpx: pip install httpx websockets", file=sys.stderr)
        return 2

    args = parse_args()
    base = args.url.rstrip("/")
    base2 = args.url2.rstrip("/")
    results: list[tuple[bool, str, str]] = []

    def note(name: str, ok: bool, detail: str = "") -> None:
        results.append((ok, name, detail))
        print(("PASS" if ok else "FAIL"), name, detail)

    client = httpx.Client(follow_redirects=False, timeout=10.0)

    r = client.get(f"{base}/")
    note(
        "unauth home redirects to login",
        r.status_code in (301, 302) and "login" in r.headers.get("location", ""),
        f"{r.status_code} {r.headers.get('location')}",
    )

    r = client.get(f"{base}/api/v1/rooms/")
    note("API without token is 401", r.status_code == 401, str(r.status_code))

    r = client.get(f"{base}/api/v1/rooms/", headers={"Authorization": "Bearer prk_nope"})
    note("API bogus token is 401", r.status_code == 401, str(r.status_code))

    r = client.get(f"{base}/accounts/login/")
    h = {k.lower(): v for k, v in r.headers.items()}
    note(
        "CSP present",
        "content-security-policy" in h or "content-security-policy-report-only" in h,
        (h.get("content-security-policy") or h.get("content-security-policy-report-only") or "")[:80],
    )
    note(
        "X-Content-Type-Options nosniff",
        h.get("x-content-type-options") == "nosniff",
        h.get("x-content-type-options") or "",
    )
    note(
        "X-Frame-Options set",
        h.get("x-frame-options") in ("DENY", "SAMEORIGIN"),
        h.get("x-frame-options") or "",
    )
    note(
        "DEBUG off (no traceback on login)",
        b"Traceback" not in r.content and b"Django Version" not in r.content,
        "",
    )

    s = httpx.Client(follow_redirects=True, timeout=10.0)
    login = s.get(f"{base}/accounts/login/")
    m = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', login.text)
    note("login CSRF token present", bool(m), "")
    if not m:
        return _finish(results)
    csrf = m.group(1)
    resp = s.post(
        f"{base}/accounts/login/",
        data={"username": "owner", "password": "password", "csrfmiddlewaretoken": csrf},
        headers={"Referer": f"{base}/accounts/login/"},
    )
    note(
        "owner login succeeds",
        resp.status_code == 200 and "/accounts/login" not in str(resp.url),
        f"{resp.status_code} {resp.url}",
    )

    home = s.get(f"{base}/")
    note("home loads after login", home.status_code == 200, str(home.status_code))
    room_ids = re.findall(r"/rooms/(\d+)/", home.text)
    note("seeded rooms visible", bool(room_ids), str(room_ids[:5]))
    room_id = room_ids[0] if room_ids else None

    if room_id:
        room = s.get(f"{base}/rooms/{room_id}/")
        note("room detail 200", room.status_code == 200, str(room.status_code))
        note("composer shell present", b'id="composer"' in room.content, "")
        note("send-capable true for owner", b'data-send-capable="true"' in room.content, "")

    s2 = httpx.Client(follow_redirects=False, timeout=10.0)
    page = s2.get(f"{base}/accounts/login/")
    csrf2 = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.text)
    if csrf2:
        post = s2.post(
            f"{base}/accounts/login/",
            data={
                "username": "member",
                "password": "password",
                "csrfmiddlewaretoken": csrf2.group(1),
            },
            headers={"Referer": f"{base}/accounts/login/"},
        )
        sc = post.headers.get("set-cookie", "")
        note("session cookie HttpOnly", "httponly" in sc.lower(), sc[:160])
        note("session cookie SameSite", "samesite" in sc.lower(), sc[:160])

    reader = httpx.Client(follow_redirects=True, timeout=10.0)
    lp = reader.get(f"{base}/accounts/login/")
    csrf = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', lp.text).group(1)
    reader.post(
        f"{base}/accounts/login/",
        data={"username": "reader", "password": "password", "csrfmiddlewaretoken": csrf},
        headers={"Referer": f"{base}/accounts/login/"},
    )
    if room_id:
        mute = reader.post(
            f"{base}/rooms/{room_id}/mute/",
            data={
                "user_id": 1,
                "minutes": 5,
                "csrfmiddlewaretoken": reader.cookies.get("csrftoken"),
            },
            headers={"Referer": f"{base}/rooms/{room_id}/"},
        )
        note(
            "reader mute denied",
            mute.status_code in (403, 404),
            str(mute.status_code),
        )
        reader_room = reader.get(f"{base}/rooms/{room_id}/")
        note(
            "reader has read-only composer status",
            b"read-only access" in reader_room.content
            or b'data-send-capable="false"' in reader_room.content,
            "",
        )

    bogus = s.get(f"{base}/rooms/999999/")
    note("missing room is 403/404", bogus.status_code in (403, 404), str(bogus.status_code))

    async def ws_unauth():
        import websockets

        url = base.replace("http://", "ws://").replace("https://", "wss://")
        url = f"{url}/ws/workspaces/1/rooms/{room_id or 1}/"
        try:
            async with websockets.connect(url, open_timeout=5) as ws:
                await asyncio.wait_for(ws.recv(), timeout=2)
                return "connected"
        except Exception as exc:  # noqa: BLE001 — probe surface
            return f"{type(exc).__name__}:{exc}"[:120]

    ws_result = asyncio.run(ws_unauth())
    note(
        "WS unauthenticated rejected",
        "connected" not in ws_result.lower(),
        ws_result,
    )

    r = client.get(f"{base}/readyz")
    note(
        "readyz omits debug flag in production",
        "debug" not in r.json(),
        r.text[:120],
    )
    r = client.get(f"{base2}/readyz")
    note("worker2 ready", r.status_code == 200 and r.json().get("ok") is True, r.text[:120])

    # Cross-worker session: cookie from worker1 should work on worker2 (shared DB sessions).
    if room_id:
        w2 = httpx.Client(follow_redirects=True, timeout=10.0, cookies=s.cookies)
        cross = w2.get(f"{base2}/rooms/{room_id}/")
        note(
            "session shared across workers",
            cross.status_code == 200 and b'id="composer"' in cross.content,
            str(cross.status_code),
        )

    return _finish(results)


def _finish(results):
    failed = [x for x in results if not x[0]]
    print("\n=== SUMMARY ===")
    print(f"{len(results) - len(failed)}/{len(results)} passed")
    for ok, name, detail in failed:
        print(f"  FAIL {name}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
