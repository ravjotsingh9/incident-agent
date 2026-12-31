"""One PING to one Redis or Valkey pod, to learn whether it demands a password."""

from __future__ import annotations

import re
import socket
import subprocess
import threading
from typing import Callable

# The only connection to an application. The port and the bytes are fixed, and no password is ever sent.
CACHE_PORT = 6379
CACHE_PING = b"PING\r\n"
CACHE_SECONDS = 10.0
FORWARD_SECONDS = 30.0
CACHE_REPLY_LIMIT = 256
CACHE_REPLIES = {
    "+PONG": (False, "The cache accepts commands without a password, so a client that sends none is not refused."),
    "-NOAUTH": (
        True,
        "The cache refuses every command until the client logs in. A client whose settings hold no password, or a wrong one, "
        "fails although the cache looks healthy.",
    ),
}
# Whether the pod of the cache defines a password tells which side changed.
CACHE_DEFINED = {
    True: "The definition of the cache can hold a password. Compare it with what its clients send.",
    False: "Nothing in the definition of the cache sets a password, so it was set while the cache ran. The running cache differs from "
    "its definition and is the object that changed. Clients that send no password still match that definition.",
}

# (pod, namespace) -> what the cache answered to CACHE_PING
Ping = Callable[[str, str], str]


def ping_cache(pod: str, namespace: str) -> str:
    """Send CACHE_PING through a port-forward that exists only for this one connection."""
    process = subprocess.Popen(
        ["kubectl", "port-forward", "--address=127.0.0.1", f"--namespace={namespace}", f"pod/{pod}", f":{CACHE_PORT}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    # Ends a port-forward that never becomes ready, which also ends the wait for its first line.
    limit = threading.Timer(FORWARD_SECONDS, process.kill)
    limit.start()
    try:
        assert process.stdout is not None
        first = process.stdout.readline()
        ready = re.search(r"127\.0\.0\.1:(\d+) ->", first)
        if ready is None:
            raise ConnectionError(first.strip() or "the port-forward timed out")
        reply = b""
        with socket.create_connection(("127.0.0.1", int(ready[1])), timeout=CACHE_SECONDS) as connection:
            connection.sendall(CACHE_PING)
            while b"\n" not in reply and len(reply) < CACHE_REPLY_LIMIT:
                part = connection.recv(CACHE_REPLY_LIMIT - len(reply))
                if not part:
                    break
                reply += part
        return reply.decode("utf-8", "replace").strip()
    finally:
        limit.cancel()
        process.kill()
        process.communicate()
