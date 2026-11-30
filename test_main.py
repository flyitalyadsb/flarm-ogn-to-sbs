#!/usr/bin/env python3
"""Tests of main.py: the SBS lines are byte-for-byte those of the image that ran until now, and
serving never waits for a slow client. Needs requirements.txt. Run: python -m unittest -v test_main.py"""
import datetime
import logging
import socket
import threading
import time
import unittest

import pytz
from ogn.parser import parse

import main

NOW = pytz.timezone("Europe/Rome").localize(datetime.datetime(2026, 11, 30, 9, 15, 42, 123456))
REF = datetime.datetime(2026, 11, 30, 8, 0, 0)
LINES = [
    "ICA4B0E3A>OGFLR,qAS,Letzi:/072319h4711.75N\\00802.59E^327/149/A=006498 id154B0E3A -3959fpm +0.0rot 19.0dB 0e -3.7kHz gps1x1",
    "ICA3D3A2C>OGFLR,qAS,EDMS:/075553h4846.63N/01133.33E'000/000/A=001473 !W96! id053D3A2C +000fpm +0.0rot 46.0dB -2.6kHz gps2x3",
    "FLRDDA5BA>APRS,qAS,LFMX:/075829h4415.41N/00600.03E'342/049/A=005524 id0ADDA5BA -454fpm -1.1rot 8.8dB 0e +51.2kHz gps4x5",
]
TS = datetime.datetime(2026, 11, 30, 7, 59, 1, 500000)
SYNTHETIC = [
    {"address": "4B0E3A", "timestamp": TS, "latitude": -33.5, "longitude": -70.25, "altitude": None},
    {"address": "4B0E3A", "timestamp": TS, "latitude": 45.0, "longitude": 9.0, "altitude": 0.0, "ground_speed": 0.0, "track": 0},
    {"address": "4B0E3A", "timestamp": TS, "latitude": 45.0, "longitude": 9.0, "altitude": 12.9},
]
# What the previous image (ghcr.io/flyitalyadsb/flarm-ogn-to-sbs:latest, sha256:45147daa..., built
# from a79da7e with ogn-client 1.2.1 and pytz 2023.3.post1) made of the beacons above, clock frozen at NOW.
GOLDEN = [
    'MSG,3,1,1,4B0E3A,1,2026/11/30,07:23:19.000,2026/11/30,09:15:42.123,,1980,275.921952624379,327,47.19583333333333,8.043166666666666,,,,,,\r\n',
    'MSG,3,1,1,3D3A2C,1,2026/11/30,07:55:53.000,2026/11/30,09:15:42.123,,448,0.0,0,48.777316666666664,11.5556,,,,,,\r\n',
    'MSG,3,1,1,DDA5BA,1,2026/11/30,07:58:29.000,2026/11/30,09:15:42.123,,1683,90.7394340845273,342,44.25683333333333,6.0005,,,,,,\r\n',
    'MSG,3,1,1,4B0E3A,1,2026/11/30,07:59:01.500,2026/11/30,09:15:42.123,,,,,-33.5,-70.25,,,,,,\r\n',
    'MSG,3,1,1,4B0E3A,1,2026/11/30,07:59:01.500,2026/11/30,09:15:42.123,,,0.0,0,45.0,9.0,,,,,,\r\n',
    'MSG,3,1,1,4B0E3A,1,2026/11/30,07:59:01.500,2026/11/30,09:15:42.123,,12,,,45.0,9.0,,,,,,\r\n',
]


def line(i):
    """A distinct, SBS-sized line (~100 bytes)."""
    return (f"MSG,3,1,1,{i:06X},1,2026/11/30,07:23:19.000,2026/11/30,09:15:42.123,,1980,"
            f"275.9,327,47.19583,8.04316,,,,,,\r\n").encode()


def wait_for(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class Reader(threading.Thread):
    """A client that reads everything as fast as it comes."""

    def __init__(self, address, rcvbuf=None):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        if rcvbuf:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        self.sock.connect(address)
        self.data = bytearray()
        self.closed = threading.Event()
        self.start()

    def run(self):
        try:
            while True:
                chunk = self.sock.recv(65536)
                if not chunk:
                    break
                self.data += chunk
        except OSError:
            pass
        self.closed.set()


class SBSLines(unittest.TestCase):
    def test_byte_identical_to_the_previous_image(self):
        beacons = [parse(l, reference_timestamp=REF, calculate_relations=True) for l in LINES] + SYNTHETIC
        self.assertEqual([main.build_sbs_message(b, "Europe/Rome", now=NOW) for b in beacons], GOLDEN)

    def test_handler_filters_and_forwards(self):
        class Fake:
            def __init__(self):
                self.got = []

            def publish(self, data):
                self.got.append(data)

            def send(self, message):
                self.got.append(message)

        server, pusher = Fake(), Fake()
        handle = main.make_beacon_handler(server, pusher, only_messages_with_icao=True)
        for l in LINES:
            handle(l)
        handle("not an aprs line")
        handle("OGNSDR>APRS,TCPIP*,qAC,GLIDERN1:>075553h v0.2.7.arm CPU:0.8 RAM:772.6/968.2MB")
        # Only the two ICA* position beacons; the FLR one, the status and the junk are not forwarded.
        self.assertEqual(len(server.got), 2)
        self.assertTrue(all(isinstance(d, bytes) for d in server.got))
        self.assertEqual([d.decode() for d in server.got], pusher.got)
        self.assertTrue(server.got[0].startswith(b"MSG,3,1,1,4B0E3A,1,"))
        self.assertTrue(server.got[1].startswith(b"MSG,3,1,1,3D3A2C,1,"))
        self.assertTrue(all(d.endswith(b",,,,,,\r\n") for d in server.got))


class Args(unittest.TestCase):
    def test_production_args_serve_only(self):
        # k8s/flyitalyadsb/base/flarm-ogn-to-sbs.yaml in nesso-labs/nesso-infra.
        a = main.parse_args(["--host=0.0.0.0", "--listen-on=3024", "--only-messages-with-icao"])
        self.assertEqual((a.host, a.listen_on, a.port), ("0.0.0.0", 3024, None))
        self.assertTrue(a.only_messages_with_icao)
        self.assertEqual(a.client_buffer, main.DEFAULT_CLIENT_BUFFER)

    def test_defaults_push_to_30003(self):
        a = main.parse_args([])
        self.assertEqual((a.host, a.port, a.listen_on), ("localhost", 30003, None))

    def test_both(self):
        a = main.parse_args(["--port=30003", "--listen-on=3024"])
        self.assertEqual((a.port, a.listen_on), (30003, 3024))


class Server(unittest.TestCase):
    def setUp(self):
        self.server = main.SBSServer("127.0.0.1", 0, max_pending=64 * 1024)
        self.addCleanup(self.server.close)
        self.addr = self.server.address

    def connect(self, **kw):
        r = Reader(self.addr, **kw)
        self.addCleanup(r.sock.close)
        return r

    def test_healthy_clients_get_the_exact_stream(self):
        a, b = self.connect(), self.connect()
        self.assertTrue(wait_for(lambda: self.server.client_count() == 2))
        sent = b"".join(line(i) for i in range(5000))
        for i in range(5000):
            self.server.publish(line(i))
        self.assertTrue(wait_for(lambda: len(a.data) == len(sent) and len(b.data) == len(sent)))
        self.assertEqual(bytes(a.data), sent)
        self.assertEqual(bytes(b.data), sent)
        self.assertEqual(self.server.dropped, 0)

    def test_stuck_client_never_delays_a_fast_one(self):
        # A client that never reads (tiny receive buffer) and one that reads everything.
        stuck = socket.socket()
        stuck.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        stuck.connect(self.addr)
        self.addCleanup(stuck.close)
        fast = self.connect()
        self.assertTrue(wait_for(lambda: self.server.client_count() == 2))

        n = 60000  # ~6 MB: far more than the stuck client's kernel buffers plus its 64 KiB queue
        sent = b"".join(line(i) for i in range(n))
        worst = 0.0
        with self.assertLogs("MAIN", level="WARNING") as logs:
            t0 = time.monotonic()
            for i in range(n):
                s = time.monotonic()
                self.server.publish(line(i))
                worst = max(worst, time.monotonic() - s)
            total = time.monotonic() - t0
            self.assertTrue(wait_for(lambda: len(fast.data) == len(sent), timeout=10))
        # The old relay blocked here for good in sendall() to the stuck client.
        self.assertLess(worst, 0.2, "one publish() waited on a client")
        self.assertLess(total, 10)
        self.assertEqual(bytes(fast.data), sent)
        self.assertEqual(self.server.dropped, 1)
        self.assertEqual(self.server.client_count(), 1)
        self.assertTrue(any("Dropping client" in m and "too slow" in m for m in logs.output), logs.output)

        # The server closed the stuck client's socket (with a reset: what was queued is stale).
        self.assertTrue(wait_for(lambda: not self.server._clients[0].dead and len(self.server._clients) == 1))
        # What it still has in its own buffers is the start of the stream, never out of order.
        # (Whether the reset then reaches it depends on the client's OS: macOS can ignore a reset
        # sent into a zero window, so the end is not asserted.)
        stuck.settimeout(1)
        got = bytearray()
        try:
            while True:
                chunk = stuck.recv(65536)
                if not chunk:
                    break
                got += chunk
        except (ConnectionResetError, TimeoutError):
            pass
        self.assertTrue(got)
        self.assertTrue(sent.startswith(bytes(got)), "a dropped client never gets data out of order")

    def test_slow_client_that_keeps_up_gets_everything(self):
        # Reads in small bites with pauses: falls behind the kernel, never past its queue limit.
        slow = socket.socket()
        slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        slow.connect(self.addr)
        self.addCleanup(slow.close)
        self.assertTrue(wait_for(lambda: self.server.client_count() == 1))
        got = bytearray()

        def read():
            slow.settimeout(5)
            while len(got) < len(sent):
                chunk = slow.recv(2048)
                if not chunk:
                    return
                got.extend(chunk)
                time.sleep(0.001)

        sent = b"".join(line(i) for i in range(2000))
        t = threading.Thread(target=read, daemon=True)
        t.start()
        for i in range(2000):
            self.server.publish(line(i))
            if i % 100 == 99:
                time.sleep(0.05)  # bursts, as from OGN
        t.join(20)
        self.assertEqual(bytes(got), sent)
        self.assertEqual(self.server.dropped, 0)

    def test_reconnect_and_a_late_client_starts_on_a_line(self):
        first = self.connect()
        self.assertTrue(wait_for(lambda: self.server.client_count() == 1))
        self.server.publish(line(1))
        self.assertTrue(wait_for(lambda: bytes(first.data) == line(1)))
        first.sock.close()
        # The server notices (read side), or at the latest on the next sends.
        for i in range(3):
            self.server.publish(line(2 + i))
            time.sleep(0.05)
        self.assertTrue(wait_for(lambda: self.server.client_count() == 0))

        again = self.connect()
        self.assertTrue(wait_for(lambda: self.server.client_count() == 1))
        self.server.publish(line(10))
        self.server.publish(line(11))
        self.assertTrue(wait_for(lambda: bytes(again.data) == line(10) + line(11)))

    def test_dropped_client_can_reconnect(self):
        self.server.max_pending = 1024
        stuck = socket.socket()
        stuck.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        stuck.connect(self.addr)
        self.addCleanup(stuck.close)
        self.assertTrue(wait_for(lambda: self.server.client_count() == 1))
        with self.assertLogs("MAIN", level="WARNING"):
            i = 0
            while self.server.dropped == 0 and i < 200000:
                self.server.publish(line(i))
                i += 1
        self.assertEqual(self.server.dropped, 1)
        self.assertTrue(wait_for(lambda: self.server.client_count() == 0))
        back = self.connect()
        self.assertTrue(wait_for(lambda: self.server.client_count() == 1))
        self.server.publish(line(7))
        self.assertTrue(wait_for(lambda: bytes(back.data) == line(7)))

    def test_probe_reads_one_byte_and_leaves(self):
        # The Kubernetes probe: connect, read one byte, exit (twice a minute in production).
        keeper = self.connect()
        for _ in range(5):
            p = socket.create_connection(self.addr, 3)
            p.settimeout(5)
            self.assertTrue(wait_for(lambda: self.server.client_count() == 2))
            self.server.publish(line(0))
            self.assertEqual(len(p.recv(1)), 1)
            p.close()
            self.server.publish(line(1))
            self.assertTrue(wait_for(lambda: self.server.client_count() == 1))
        self.assertTrue(wait_for(lambda: len(keeper.data) == 10 * len(line(0))))
        self.assertEqual(bytes(keeper.data), (line(0) + line(1)) * 5)
        self.assertEqual(self.server.dropped, 0)

    def test_half_closed_client_still_receives(self):
        # e.g. `nc host 3024 </dev/null`: closes its sending side at once, keeps reading.
        r = self.connect()
        r.sock.shutdown(socket.SHUT_WR)
        self.assertTrue(wait_for(lambda: self.server.client_count() == 1))
        time.sleep(0.1)
        self.server.publish(line(3))
        self.assertTrue(wait_for(lambda: bytes(r.data) == line(3)))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    unittest.main(verbosity=2)
