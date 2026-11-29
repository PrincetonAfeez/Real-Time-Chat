"""Ephemeral presence and typing state.

Presence is *not* durable. It is derived from live socket connections, it is
wrong the moment a process dies, and writing it to the database would mean a row
update per heartbeat per user. It therefore lives in the cache with a TTL that
outlives one heartbeat interval and nothing more: if the cache is wiped, the
worst outcome is an empty presence list that refills on the next heartbeat.

Updates use a short cache lock so two workers cannot silently drop each other's
writes when mutating the same room map.

Presence keys are per connection (``user_id:connection_id``) so one tab closing
does not mark the user offline while another tab is still live. An announced-
roster cache entry lets heartbeats broadcast silent TTL expiries.
"""

import time

from django.core.cache import cache

PRESENCE_TTL_SECONDS = 75
HEARTBEAT_SECONDS = 25
TYPING_TTL_SECONDS = 6
MAX_TRACKED_PER_ROOM = 200
_LOCK_ATTEMPTS = 25
_LOCK_SLEEP = 0.01


def _room_key(room_id):
    return f"pulseroom:presence:room:{room_id}"


def _announced_key(room_id):
    return f"pulseroom:presence:announced:{room_id}"


def _version_key(room_id):
    return f"pulseroom:presence:version:{room_id}"


def _typing_key(room_id):
    return f"pulseroom:typing:room:{room_id}"


def _connection_key(user_id, connection_id):
    return f"{user_id}:{connection_id or 'default'}"


def _prune(entries, ttl):
    cutoff = time.time() - ttl
    return {key: value for key, value in entries.items() if value.get("at", 0) >= cutoff}


def _names_from(entries):
    return sorted({entry["username"] for entry in entries.values()})


def _read(key, ttl):
    return _prune(cache.get(key) or {}, ttl)


def _with_lock(key, mutate, ttl_store):
    """Serialize read-modify-write of a presence/typing map."""
    lock_key = f"{key}:lock"
    for _ in range(_LOCK_ATTEMPTS):
        if cache.add(lock_key, "1", timeout=2):
            try:
                entries = _read(key, ttl_store)
                result = mutate(entries)
                cache.set(key, entries, ttl_store * 2 if ttl_store == PRESENCE_TTL_SECONDS else ttl_store * 4)
                return result
            finally:
                cache.delete(lock_key)
        time.sleep(_LOCK_SLEEP)
    # Contended lock: still apply once without the lock rather than dropping the update.
    entries = _read(key, ttl_store)
    result = mutate(entries)
    cache.set(key, entries, ttl_store * 2 if ttl_store == PRESENCE_TTL_SECONDS else ttl_store * 4)
    return result


def _bump_version(room_id):
    key = _version_key(room_id)
    try:
        return int(cache.incr(key))
    except ValueError:
        cache.add(key, 1, timeout=PRESENCE_TTL_SECONDS * 4)
        try:
            return int(cache.incr(key))
        except ValueError:
            cache.set(key, 1, timeout=PRESENCE_TTL_SECONDS * 4)
            return 1


def _roster_changed(room_id, names):
    """Return True when ``names`` differs from the last announced roster."""
    key = _announced_key(room_id)
    previous = cache.get(key)
    if previous == names:
        return False
    cache.set(key, names, PRESENCE_TTL_SECONDS * 2)
    return True


def mark_announced(room_id):
    """Snapshot the current roster as announced and return ``(names, version)``."""
    names = present_users(room_id)
    cache.set(_announced_key(room_id), names, PRESENCE_TTL_SECONDS * 2)
    return names, _bump_version(room_id)


def touch(room_id, user_id, username, connection_id=None):
    """Record that ``user_id`` is connected to ``room_id`` right now.

    Returns True when the visible roster changed (join or silent expiry).
    """
    key = _room_key(room_id)
    conn_key = _connection_key(user_id, connection_id)

    def mutate(entries):
        entries[conn_key] = {
            "at": time.time(),
            "username": username,
            "user_id": user_id,
        }
        if len(entries) > MAX_TRACKED_PER_ROOM:
            newest = sorted(entries.items(), key=lambda item: item[1]["at"], reverse=True)
            entries.clear()
            entries.update(dict(newest[:MAX_TRACKED_PER_ROOM]))
        return _names_from(entries)

    names = _with_lock(key, mutate, PRESENCE_TTL_SECONDS)
    return _roster_changed(room_id, names)


def leave(room_id, user_id, connection_id=None):
    """Drop one connection. Returns True when the visible roster changed."""
    key = _room_key(room_id)
    conn_key = _connection_key(user_id, connection_id)

    def mutate(entries):
        entries.pop(conn_key, None)
        return _names_from(entries)

    names = _with_lock(key, mutate, PRESENCE_TTL_SECONDS)
    return _roster_changed(room_id, names)


def present_users(room_id):
    """Usernames currently connected, sorted for a stable render."""
    entries = _read(_room_key(room_id), PRESENCE_TTL_SECONDS)
    return _names_from(entries)


def set_typing(room_id, user_id, username, typing=True):
    key = _typing_key(room_id)

    def mutate(entries):
        if typing:
            entries[str(user_id)] = {"at": time.time(), "username": username}
        else:
            entries.pop(str(user_id), None)
        return entries

    return _with_lock(key, mutate, TYPING_TTL_SECONDS)


def typing_users(room_id, exclude_user_id=None):
    entries = _read(_typing_key(room_id), TYPING_TTL_SECONDS)
    if exclude_user_id is not None:
        entries.pop(str(exclude_user_id), None)
    return sorted({entry["username"] for entry in entries.values()})
