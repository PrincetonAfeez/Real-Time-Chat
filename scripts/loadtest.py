#!/usr/bin/env python
"""Capacity probe for the realtime path.

Opens N authenticated WebSocket connections to one room, has a fraction of them
send messages at a fixed rate, and measures how long each broadcast takes to
reach the other participants.

This is a capacity probe, not a benchmark suite: it answers "how many concurrent
sockets does one worker hold, and what does fan-out latency look like at that
size" - which is the number that decides how many workers to run.

Usage:

    python scripts/loadtest.py --url http://127.0.0.1:8000 \\
        --room 1 --workspace 1 --user owner --password password \\
        --connections 50 --senders 5 --duration 30

Requires: pip install websockets httpx
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--workspace", type=int, required=True)
    parser.add_argument("--room", type=int, required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--connections", type=int, default=50)
    parser.add_argument("--senders", type=int, default=5)
    parser.add_argument("--rate", type=float, default=1.0, help="Messages per second per sender.")
    parser.add_argument("--duration", type=int, default=30, help="Seconds.")
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit the result as one JSON object (for recording or CI thresholds).",
    )
    return parser.parse_args(argv)


def summarize(args, opened, received, latencies, errors):
    """Reduce a run to a machine-readable record - the row you paste into the log."""
    ordered = sorted(latencies)

    def percentile(fraction):
        if not ordered:
            return None
        index = max(0, min(len(ordered) - 1, int(len(ordered) * fraction) - 1))
        return round(ordered[index] * 1000, 1)

    return {
        "connections_requested": args.connections,
        "connections_opened": opened,
        "senders": args.senders,
        "rate_per_sender": args.rate,
        "duration_seconds": args.duration,
        "frames_received": received,
        "errors": errors,
        "fanout_samples": len(ordered),
        "fanout_p50_ms": percentile(0.50),
        "fanout_p95_ms": percentile(0.95),
        "fanout_max_ms": round(ordered[-1] * 1000, 1) if ordered else None,
    }


async def login(base_url, username, password):
    import httpx

    async with httpx.AsyncClient(base_url=base_url, follow_redirects=True) as client:
        page = await client.get("/accounts/login/")
        token = client.cookies.get("csrftoken", "")
        response = await client.post(
            "/accounts/login/",
            data={"username": username, "password": password, "csrfmiddlewaretoken": token},
            headers={"Referer": str(page.url)},
        )
        if "sessionid" not in client.cookies:
            raise SystemExit(f"login failed ({response.status_code})")
        return client.cookies.get("sessionid")


async def run(args):
    import websockets

    session = await login(args.url, args.user, args.password)
    ws_url = args.url.replace("http://", "ws://").replace("https://", "wss://")
    endpoint = f"{ws_url}/ws/workspaces/{args.workspace}/rooms/{args.room}/"
    headers = {"Cookie": f"sessionid={session}", "Origin": args.url}

    latencies: list[float] = []
    sent_at: dict[str, float] = {}
    errors = 0
    received = 0
    stop = time.monotonic() + args.duration

    async def receiver(socket, is_sender):
        nonlocal received, errors
        try:
            while time.monotonic() < stop:
                frame = await asyncio.wait_for(socket.recv(), timeout=2)
                received += 1
                # Fragments are HTML; find the probe marker a sender embedded.
                marker = _extract_marker(frame)
                if marker and marker in sent_at and not is_sender:
                    latencies.append(time.monotonic() - sent_at[marker])
        except TimeoutError:
            pass
        except Exception:
            errors += 1

    async def sender(socket):
        nonlocal errors
        interval = 1.0 / max(args.rate, 0.01)
        while time.monotonic() < stop:
            marker = uuid.uuid4().hex[:12]
            sent_at[marker] = time.monotonic()
            try:
                await socket.send(
                    json.dumps(
                        {
                            "type": "message.send",
                            "body": f"loadtest {marker}",
                            "client_message_id": marker,
                        }
                    )
                )
            except Exception:
                errors += 1
                return
            await asyncio.sleep(interval)

    sockets = []
    tasks = []
    opened = 0
    try:
        for index in range(args.connections):
            try:
                socket = await websockets.connect(endpoint, additional_headers=headers)
            except Exception as exc:
                print(f"connection {index} failed: {exc}", file=sys.stderr)
                errors += 1
                continue
            opened += 1
            sockets.append(socket)
            is_sender = index < args.senders
            tasks.append(asyncio.create_task(receiver(socket, is_sender)))
            if is_sender:
                tasks.append(asyncio.create_task(sender(socket)))

        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for socket in sockets:
            await socket.close()

    result = summarize(args, opened, received, latencies, errors)
    if args.as_json:
        print(json.dumps(result))
    else:
        report(result)
    return result


def _extract_marker(frame):
    needle = "loadtest "
    start = frame.find(needle)
    if start == -1:
        return None
    return frame[start + len(needle) : start + len(needle) + 12]


def report(result):
    print("\n=== PulseRoom capacity probe ===")
    print(f"connections requested : {result['connections_requested']}")
    print(f"connections opened    : {result['connections_opened']}")
    print(
        f"senders               : {result['senders']} @ {result['rate_per_sender']}/s "
        f"for {result['duration_seconds']}s"
    )
    print(f"frames received       : {result['frames_received']}")
    print(f"errors                : {result['errors']}")
    if result["fanout_samples"]:
        print(f"fan-out samples       : {result['fanout_samples']}")
        print(f"  p50 : {result['fanout_p50_ms']} ms")
        print(f"  p95 : {result['fanout_p95_ms']} ms")
        print(f"  max : {result['fanout_max_ms']} ms")
    else:
        print("fan-out samples       : none (no non-sender received a probe message)")


if __name__ == "__main__":
    asyncio.run(run(parse_args()))
