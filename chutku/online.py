"""Is the internet (Google's Gemini endpoint) reachable right now? A quick, cached check so offline Chutku goes
straight to its local models instead of waiting for network timeouts."""
from __future__ import annotations

import socket
import threading
import time

GEMINI_HOST = "generativelanguage.googleapis.com"
TTL_SECONDS = 30
_cache = {}
_lock = threading.Lock()


def offline_mode(base=None):
    """The owner's switch ("offline mode on"): local models only, even with internet. CHUTKU_OFFLINE=1 does the same."""
    import os
    if os.environ.get("CHUTKU_OFFLINE") == "1":
        return True
    from pathlib import Path
    from chutku.core.preferences import Preferences
    try:
        from chutku.core.paths import home
        return bool(Preferences(Path(base) if base else home()).load()
                    .get("offline_mode", False))
    except (OSError, ValueError):
        return False


OFFLINE_TTL_SECONDS = 5   # a blip at boot must not send 30 s of requests to the slow local model (2026-12-14)
INTERNET_HOSTS = ("www.google.com", "1.1.1.1")   # the internet itself, apart from Gemini's endpoint


def _resolve(host, port, timeout):
    """getaddrinfo with a time limit: a DNS lookup has none of its own, and every Ctrl+Alt+Space waited for it."""
    found = {}

    def work():
        try:
            found["addresses"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            pass
    worker = threading.Thread(target=work, name="chutku-dns", daemon=True)
    worker.start()
    worker.join(timeout)
    return found.get("addresses") or []


def reachable(host=GEMINI_HOST, *, port=443, timeout=1.5, now=None):
    if host == GEMINI_HOST and offline_mode():
        return False
    now = now or time.monotonic()
    with _lock:
        hit = _cache.get(host)
        if hit and now - hit[0] < (TTL_SECONDS if hit[1] else OFFLINE_TTL_SECONDS):
            return hit[1]
    ok = False
    for family, kind, proto, _name, address in _resolve(host, port, timeout)[:2]:
        try:
            with socket.socket(family, kind, proto) as connection:
                connection.settimeout(timeout)
                connection.connect(address)
                ok = True
                break
        except OSError:
            continue
    with _lock:
        _cache[host] = (now, ok)
    return ok


def internet_up(now=None):
    """Is there internet at all? (Gemini's endpoint can be blocked on a college network while everything else works.)"""
    return any(reachable(host, now=now) for host in (GEMINI_HOST,) + INTERNET_HOSTS)


def forget():
    with _lock:
        _cache.clear()
