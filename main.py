"""Flarm-ogn-to-sbs: OGN (FLARM) APRS beacons to an SBS (BaseStation) stream.

Two outputs, either or both:
  --listen-on PORT  serve the SBS lines to every TCP client that connects, e.g. readsb's
                    --net-connector=<this host>,PORT,sbs_in;
  --port PORT       push them to --host:PORT, e.g. readsb's SBS input port.
With neither, it pushes to --host:30003.

Serving never waits for a client: each client has its own bounded queue, filled with
non-blocking sends, and a client that cannot keep up is disconnected (and logged) while
the others carry on (SBSServer).
"""
import argparse
import datetime
import logging
import os
import selectors
import socket
import struct
import threading
import time

import pytz
from ogn.parser import parse, ParseError
from ogn.parser.utils import FEETS_TO_METER, FPM_TO_MS, KNOTS_TO_MS, KPH_TO_MS

logger = logging.getLogger("MAIN")

DEFAULT_PUSH_PORT = 30003
# Per-client queue limit. The kernel's own send buffer comes first; this is what a client may
# fall behind on top of it before it is disconnected. An SBS line is ~130 bytes: 256 KiB is
# ~2,000 lines, about 3 minutes of the ICAO-only feed on a winter evening (~11 lines/s) and
# still several seconds at many times that rate. A client that reads at all never gets near it.
DEFAULT_CLIENT_BUFFER = 256 * 1024


class _Client:
    __slots__ = ("sock", "addr", "pending", "dead", "eof", "events", "connected_at", "sent")

    def __init__(self, sock, addr):
        self.sock = sock
        self.addr = addr
        self.pending = bytearray()  # accepted for this client, not yet taken by the kernel
        self.dead = False           # dropped: the I/O thread closes the socket
        self.eof = False            # the client closed its sending side; we keep sending
        self.events = 0             # selector events registered for it
        self.connected_at = time.monotonic()
        self.sent = 0


class SBSServer:
    """Serves the SBS stream to any number of TCP clients. publish() never blocks on a client.

    publish() hands each client the message with a non-blocking send(). What the kernel does not
    take at once waits in that client's own queue, drained by the I/O thread as the socket becomes
    writable; later messages queue behind it, so each client gets the stream unchanged and in
    order. A client whose queue would grow past max_pending bytes is disconnected and logged; it
    can reconnect, and starts again at the next message. The other clients never wait for it.

    The I/O thread owns the listening socket and the selector: it accepts clients, drains the
    queues and closes the sockets of dropped clients. The lock guards the client list, the queues
    and every send().
    """

    def __init__(self, host, port, max_pending=DEFAULT_CLIENT_BUFFER, backlog=16):
        self.max_pending = max_pending
        self.dropped = 0
        self._lock = threading.Lock()
        self._clients = []
        self._sel = selectors.DefaultSelector()
        self._listener = socket.create_server((host, port), backlog=backlog)
        self._listener.setblocking(False)
        self.address = self._listener.getsockname()
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._sel.register(self._listener, selectors.EVENT_READ)
        self._sel.register(self._wake_r, selectors.EVENT_READ)
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="sbs-server", daemon=True)
        self._thread.start()
        logger.info(f"Listening for incoming connections on {host}:{port}")

    # --- called from the OGN thread ---------------------------------------------------------

    def publish(self, data):
        """Queue `data` (bytes) for every connected client, without blocking on any of them."""
        wake = False
        with self._lock:
            for c in self._clients:
                if c.dead:
                    continue
                rest = data
                if not c.pending:
                    try:
                        n = c.sock.send(data)
                    except (BlockingIOError, InterruptedError):
                        n = 0
                    except OSError as e:
                        self._drop(c, f"send failed: {e}", logging.INFO)
                        wake = True
                        continue
                    c.sent += n
                    if n == len(data):
                        continue
                    rest = data[n:]
                    wake = True  # the queue was empty: the I/O thread must watch for writable
                if len(c.pending) + len(rest) > self.max_pending:
                    self._drop(c, f"too slow, {len(c.pending) + len(rest)} bytes waiting "
                                  f"(limit {self.max_pending})", logging.WARNING)
                    wake = True
                    continue
                c.pending += rest
        if wake:
            self._wake()

    def client_count(self):
        with self._lock:
            return sum(1 for c in self._clients if not c.dead)

    def close(self):
        """Stop the I/O thread and close every socket (tests; the process never stops it)."""
        self._stopping = True
        self._wake()
        self._thread.join(5)
        with self._lock:
            for c in self._clients:
                c.sock.close()
            self._clients = []
        self._sel.close()
        self._listener.close()
        self._wake_r.close()
        self._wake_w.close()

    # --- internals ------------------------------------------------------------------------------

    def _drop(self, c, why, level):
        """Mark a client for closing (lock held). The I/O thread closes its socket."""
        if c.dead:
            return
        c.dead = True
        if level >= logging.WARNING:
            self.dropped += 1
            # The queue is all stale data now; a reset frees the socket at once.
            try:
                c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            except OSError:
                pass
            logger.warning(f"Dropping client {c.addr}: {why}; connected {time.monotonic() - c.connected_at:.0f} s, "
                           f"{c.sent} bytes sent ({self.dropped} dropped since start)")
        else:
            logger.log(level, f"Client {c.addr} disconnected: {why}")
        c.pending = bytearray()

    def _wake(self):
        try:
            self._wake_w.send(b"\0")
        except OSError:
            pass  # full of wake-ups already (or closing): the I/O thread looks anyway

    def _run(self):
        try:
            while not self._stopping:
                self._sync()
                for key, mask in self._sel.select():
                    if key.fileobj is self._listener:
                        self._accept()
                    elif key.fileobj is self._wake_r:
                        try:
                            while self._wake_r.recv(4096):
                                pass
                        except (BlockingIOError, InterruptedError):
                            pass
                    else:
                        if mask & selectors.EVENT_READ:
                            self._read(key.data)
                        if mask & selectors.EVENT_WRITE:
                            self._flush(key.data)
        except Exception:
            if self._stopping:
                return
            # Without this thread nobody is served: exit, and let the orchestrator restart us.
            logger.exception("SBS server thread failed; exiting")
            logging.shutdown()
            os._exit(1)

    def _sync(self):
        """Close dropped clients and register what each live one needs (lock taken here)."""
        with self._lock:
            live = []
            for c in self._clients:
                if c.dead:
                    if c.events:
                        self._sel.unregister(c.sock)
                    c.sock.close()
                    continue
                live.append(c)
                want = (0 if c.eof else selectors.EVENT_READ) | (selectors.EVENT_WRITE if c.pending else 0)
                if want != c.events:
                    if not want:
                        self._sel.unregister(c.sock)
                    elif c.events:
                        self._sel.modify(c.sock, want, c)
                    else:
                        self._sel.register(c.sock, want, c)
                    c.events = want
            self._clients = live

    def _accept(self):
        while True:
            try:
                sock, addr = self._listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError as e:
                logger.error(f"Failed to accept a connection: {e}")
                time.sleep(0.1)  # e.g. out of file descriptors: don't spin
                return
            sock.setblocking(False)
            with self._lock:
                self._clients.append(_Client(sock, addr))
            logger.info(f"Accepted connection from {addr}")

    def _read(self, c):
        """Clients send nothing we use: read and discard, to notice a close."""
        try:
            data = c.sock.recv(4096)
        except (BlockingIOError, InterruptedError):
            return
        except OSError as e:
            with self._lock:
                self._drop(c, str(e), logging.INFO)
            return
        if not data:
            # Half-closed: it may still read (e.g. `nc host port </dev/null`). A peer that is
            # really gone shows up as a send error on the next message.
            c.eof = True

    def _flush(self, c):
        with self._lock:
            if c.dead or not c.pending:
                return
            try:
                n = c.sock.send(c.pending)
            except (BlockingIOError, InterruptedError):
                return
            except OSError as e:
                self._drop(c, f"send failed: {e}", logging.INFO)
                return
            del c.pending[:n]
            c.sent += n


class SBSPusher:
    """Pushes the SBS lines to one server (--port), e.g. readsb's SBS input."""

    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.socket = None
        self.connect()

    def connect(self):
        """Establishes a connection as a client."""
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.connect((self.host, self.port))

    def send(self, message):
        """Sends the message to the server."""
        if self.socket is None:
            self.connect()
        try:
            self.socket.sendall(message.encode())
            logger.debug(f"SBS message sent: {message}")
        except socket.error as e:
            logger.error(f"Failed to send message to server: {e}")
            logger.error("Reconnecting to the server...")
            time.sleep(1)

    def close(self):
        """Closes the connection."""
        if self.socket:
            self.socket.close()
            self.socket = None


def _aprs_whole(value, factor):
    """An ogn-parser value back in the beacon's own unit, as a whole number. ogn-parser made it
    as <APRS integer> * factor, so this is that integer again (round() absorbs the float error)."""
    return str(round(value / factor))


def build_sbs_message(beacon, timezone="Europe/Rome", now=None):
    """One SBS (BaseStation) MSG,3 line.

    SBS wants altitude in feet, ground speed in knots, track in degrees and vertical rate in
    feet per minute, as whole numbers. The APRS beacon has exactly those (A=006498, 327/149,
    -3959fpm), but ogn-parser turns them into metres, km/h and m/s; they go back with the
    parser's own factors, so the line carries the beacon's integers. A missing value is an
    empty field (readsb's sbs_in then leaves that value as it was). So is the course 000: in
    APRS a course is 001-360 (360 = north) and 000 means unknown, which ogn-parser turns into
    track 0; sent as 0 it would be a track due north.
    """
    if now is None:
        now = datetime.datetime.now(pytz.timezone(timezone))

    altitude = beacon.get("altitude")          # m (APRS A=, feet above MSL)
    ground_speed = beacon.get("ground_speed")  # km/h (APRS speed, knots)
    track = beacon.get("track")                # degrees (APRS course)
    climb_rate = beacon.get("climb_rate")      # m/s (OGN comment, feet per minute)

    # Create base SBS string with required fields
    sbs_parts = [
        "MSG,3,1,1",
        beacon["address"],
        "1",
        beacon["timestamp"].strftime("%Y/%m/%d,%X.%f")[:23],
        now.strftime("%Y/%m/%d,%X.%f")[:23],
        "",
        # 0 stays empty, as it always has.
        _aprs_whole(altitude, FEETS_TO_METER) if altitude else "",
        _aprs_whole(ground_speed, KNOTS_TO_MS / KPH_TO_MS) if ground_speed is not None else "",
        str(int(track)) if track else "",  # None (no course) or 0 (APRS 000, unknown)
        str(beacon["latitude"]),
        str(beacon["longitude"]),
        _aprs_whole(climb_rate, FPM_TO_MS) if climb_rate is not None else "",
        ",,,,"
    ]
    sbs = ','.join(sbs_parts) + chr(13) + chr(10)  # Device Control 3 (oft. XOFF) Data Line Escape
    return sbs


def make_beacon_handler(server=None, pusher=None, only_messages_with_icao=False, timezone="Europe/Rome"):
    """The callback for AprsClient.run(): one APRS line in, one SBS line out to each output."""

    def process_beacon(raw_message):
        try:
            beacon = parse(raw_message, calculate_relations=True)

            if not beacon.get('aprs_type', '').startswith('position'):
                return

            # Check for mandatory fields
            if not all(key in beacon for key in ["name", "address", "latitude", "longitude"]):
                return

            # Check if message should contain ICAO
            if only_messages_with_icao and not beacon["name"].startswith("ICA"):
                return

            sbs = build_sbs_message(beacon, timezone)
            if server is not None:
                server.publish(sbs.encode())
            if pusher is not None:
                pusher.send(sbs)

        except (ParseError, NotImplementedError, AttributeError) as e:
            logger.debug(f"Error processing beacon: {e}")

    return process_beacon


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Execute the Flarm-ogn script with custom configurations.")
    parser.add_argument('--host', default="localhost", help="If used with --listen-on, the "
                                                           "address that utility binds else the address "
                                                           "of readsb.")
    parser.add_argument('--port', type=int, default=None,
                        help=f"Push the SBS stream to --host on this port. Default {DEFAULT_PUSH_PORT} "
                             "when --listen-on is not given.")
    parser.add_argument('--listen-on', type=int, default=None,
                        help="Serve the SBS stream to the clients that connect to this port.")
    parser.add_argument('--client-buffer', type=int, default=DEFAULT_CLIENT_BUFFER,
                        help="With --listen-on: bytes a client may fall behind before it is disconnected "
                             f"(default {DEFAULT_CLIENT_BUFFER}).")

    parser.add_argument('--only-messages-with-icao', action="store_true", help="Forward to readsb only messages with ICAO.")
    parser.add_argument('--location-filter', default=None, action="store",
                        help="Filter data by location coordinates (format: lat,long,radius). Example: 45.5,10.2,500 filters planes within 500nm from the point with latitude 45.2 and longitude 10.2")
    parser.add_argument('--timezone', default="Europe/Rome", help="Timezone.")
    parser.add_argument('--debug', action="store_true", help="Enable debug logging.")
    args = parser.parse_args(argv)
    if args.port is None and args.listen_on is None:
        args.port = DEFAULT_PUSH_PORT
    return args


def main(argv=None):
    from ogn.client import AprsClient

    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO)
    logger.warning("Starting Flarm ogn to sbs!")

    server = SBSServer(args.host, args.listen_on, args.client_buffer) if args.listen_on else None
    pusher = SBSPusher(args.host, args.port) if args.port else None
    process_beacon = make_beacon_handler(server, pusher, args.only_messages_with_icao, args.timezone)

    if args.location_filter:
        tp = tuple(args.location_filter.split(","))
        aprs_filter = f"r/{tp[0]}/{tp[1]}/{tp[2]}"
        client = AprsClient(aprs_user='N0CALL', aprs_filter=aprs_filter)
    else:
        client = AprsClient(aprs_user='N0CALL')
    try:
        client.connect()
        client.run(callback=process_beacon, autoreconnect=True)
    except KeyboardInterrupt:
        logger.info('Stopping ogn gateway due to keyboard interruption')

    finally:
        client.disconnect()


if __name__ == "__main__":
    main()
