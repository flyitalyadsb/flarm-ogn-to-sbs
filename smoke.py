#!/usr/bin/env python3
"""Smoke test of a running flarm-ogn-to-sbs (CI runs it against the built image, live OGN feed):
a client connects, gets SBS lines within WAIT_S, every line well formed; a second client that
never reads is connected throughout and must not hold the first one up.

    python3 smoke.py <host> <port> [wait_s] [window_s]
"""
import socket
import sys
import time

host, port = sys.argv[1], int(sys.argv[2])
WAIT_S = float(sys.argv[3]) if len(sys.argv) > 3 else 300
WINDOW_S = float(sys.argv[4]) if len(sys.argv) > 4 else 60


def connect():
    deadline = time.monotonic() + 60
    while True:
        try:
            return socket.create_connection((host, port), 5)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


stuck = connect()  # never reads
stuck.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
c = connect()
c.settimeout(WAIT_S)
buf = b""
t0 = time.monotonic()
while b"\r\n" not in buf:
    chunk = c.recv(65536)
    if not chunk:
        sys.exit("::error::the relay closed the connection")
    buf += chunk
first = time.monotonic() - t0
c.settimeout(5)
end = time.monotonic() + WINDOW_S
while time.monotonic() < end:
    try:
        chunk = c.recv(65536)
    except socket.timeout:
        continue
    if not chunk:
        sys.exit("::error::the relay closed the connection")
    buf += chunk

lines = buf.split(b"\r\n")
complete = lines[:-1]
bad = [l for l in complete if not l.startswith(b"MSG,3,1,1,") or l.count(b",") != 21]
print(f"first line after {first:.1f} s; {len(complete)} lines in ~{WINDOW_S:.0f} s "
      f"({len(complete) / WINDOW_S:.1f}/s, {len(buf) / WINDOW_S / 1024:.1f} KiB/s); e.g. {complete[0].decode()}")
if bad:
    sys.exit(f"::error::{len(bad)} malformed lines, e.g. {bad[0]!r}")
stuck.close()
c.close()
print("smoke ok")
