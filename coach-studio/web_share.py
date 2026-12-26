"""One user-selected tab, sent to a single desktop session over loopback."""
from dataclasses import asdict, dataclass
from io import BytesIO
import json
import logging
from pathlib import Path
import secrets
from threading import Condition, Thread
import time

from PIL import Image
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

PAGE = Path(__file__).with_name("share_tab.html")
MAX_IMAGE = 3 * 1024 * 1024
FRESH_FOR = 1.6
WAITING = "Choose your game tab on the local sharing page."
PAUSED = "Sharing paused. Check the layout on the sharing page."
STALE = "No fresh frames. Make sure the game tab is still visible."
CLOSED = "Tab sharing ended."


def _box(raw):
    if (not isinstance(raw, list) or len(raw) != 4
            or any(type(v) not in (float, int) or not 0 <= v <= 1 for v in raw)):
        raise ValueError("Expected four relative coordinates.")
    x, y, right, bottom = raw
    if right - x < .015 or bottom - y < .015:
        raise ValueError("Make the selection a little larger.")
    return tuple(raw)


@dataclass(frozen=True)
class Layout:
    width: int
    height: int
    hole: tuple
    board: tuple
    opponents: int
    seats: tuple = ()
    pot: tuple | None = None
    controls: tuple | None = None
    automatic: bool = False
    tournament_blinds: tuple[int, int] | None = None
    tournament_level: int | None = None

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict):
            raise ValueError("No table layout.")
        w, h, opponents = (value.get(k) for k in ("width", "height", "opponents"))
        auto = value.get("automatic", False)
        if (type(w) is not int or type(h) is not int or not 480 <= w <= 2560 or not 270 <= h <= 1600
                or type(auto) is not bool or type(opponents) is not int
                or not (0 if auto else 1) <= opponents <= 7):
            raise ValueError("Check the tab size and number of opponents.")
        if auto:
            return cls(w, h, (), (), opponents, automatic=True)
        hole, board = _box(value.get("hole")), _box(value.get("board"))
        if (min(hole[2], board[2]) > max(hole[0], board[0])
                and min(hole[3], board[3]) > max(hole[1], board[1])):
            raise ValueError("Keep your cards and the board separate.")
        seats = value.get("seats", [])
        if not isinstance(seats, list) or (seats and len(seats) != opponents + 1):
            raise ValueError("Mark between two and eight seats.")
        if not seats:
            return cls(w, h, hole, board, opponents)
        pairs = []
        for pair in seats:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Each seat needs its own bet area.")
            pairs.append((_box(pair[0]), _box(pair[1])))
        if any(len(set(group)) != len(pairs) for group in zip(*pairs)):
            raise ValueError("Give each seat and bet a separate area.")
        return cls(w, h, hole, board, opponents, tuple(pairs), _box(value.get("pot")),
                   _box(value.get("controls")))

    @classmethod
    def restore(cls, text):
        try:
            return cls.parse(json.loads(text))
        except (TypeError, ValueError, OverflowError, RecursionError):
            return None

    def encode(self):
        return json.dumps(asdict(self), separators=(",", ":"))


def check_image(jpeg, layout):
    # Bound memory before the preview or the vision worker decodes anything.
    if (not layout or not isinstance(jpeg, bytes) or len(jpeg) > MAX_IMAGE
            or not jpeg.endswith(b"\xff\xd9")):
        raise ValueError("Expected a JPEG from a configured tab.")
    with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
        if image.size != (layout.width, layout.height) or image.mode != "RGB":
            raise ValueError("The tab size changed. Check the layout again.")


class WebShare:
    """Serve the permission page and hold at most one unprocessed video frame."""

    def __init__(self, saved=None):
        self.saved = saved
        self.layout = self.latest = self.client = None
        self.accepted = None
        self.status = WAITING
        self.changed = Condition()
        self.closed = False
        self.generation = 0
        self.started = time.monotonic()
        self.key = secrets.token_urlsafe(32)
        self.page = PAGE.read_text(encoding="utf-8")
        self.encoder = PAGE.with_name("tab_encoder.js").read_text(encoding="utf-8")
        # Don't log URLs or arbitrary input from a browser on the machine.
        quiet = logging.Logger("Sharingan tab", level=logging.CRITICAL)
        quiet.addHandler(logging.NullHandler())
        self.server = serve(self._handle, "127.0.0.1", 0, process_request=self._request,
                            compression=None, server_header=None, max_size=MAX_IMAGE, max_queue=2,
                            open_timeout=3, close_timeout=.4, ping_interval=5, ping_timeout=5, logger=quiet)
        self.host = "127.0.0.1:" + str(self.server.socket.getsockname()[1])
        self.origin = "http://" + self.host
        self.url = self.origin + "/#" + self.key
        self.worker = Thread(target=self.server.serve_forever, name="Coach tab", daemon=True)
        self.worker.start()

    def _request(self, conn, request):
        headers = request.headers
        if self.closed or headers.get_all("Host") != [self.host]:
            return conn.respond(403, "This session isn't available.")
        if request.path == "/tab_encoder.js" and not headers.get_all("Upgrade"):
            response = conn.respond(200, self.encoder)
            del response.headers["Content-Type"]
            response.headers["Content-Type"] = "text/javascript; charset=utf-8"
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Content-Security-Policy"] = "default-src 'none'"
            return response
        if request.path == "/" and not headers.get_all("Upgrade"):
            nonce = secrets.token_urlsafe(24)
            response = conn.respond(200, self.page.replace("SCRIPT_NONCE", nonce))
            del response.headers["Content-Type"]
            response.headers["Content-Type"] = "text/html; charset=utf-8"
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Permissions-Policy"] = "display-capture=(self), microphone=(), camera=()"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
                f"connect-src ws://{self.host}; script-src 'nonce-{nonce}'; "
                "worker-src 'self'; style-src 'unsafe-inline'; img-src data:; media-src blob:")
            return response
        if (headers.get_all("Origin") != [self.origin]
                or not secrets.compare_digest(request.path.encode(), ("/tab/" + self.key).encode())):
            return conn.respond(403, "Open a new share from Coach.")
        return None

    def _reset(self, message, layout=None):
        with self.changed:
            self.generation += 1
            self.layout = layout
            self.status = message
            self.latest = None
            self.changed.notify_all()

    def _handle(self, conn):
        with self.changed:
            if self.closed or self.client is not None:
                return
            self.client = conn
        try:
            conn.send(self.saved.encode() if self.saved else "null")
            for packet in conn:
                if self.closed:
                    break
                if packet == "pause":
                    self._reset(PAUSED)
                elif isinstance(packet, str):
                    layout = Layout.restore(packet) if len(packet) < 8192 else None
                    if not layout:
                        self._reset(PAUSED)
                        conn.send("layout-error")
                        continue
                    self._reset("Waiting for the first frame from your tab.", layout)
                    self.accepted = layout
                    conn.send("ready")
                else:
                    check_image(packet, self.layout)
                    with self.changed:
                        if self.closed:
                            break
                        received = time.monotonic()
                        # A resumed frame can beat the consumer's timeout by
                        # one poll. Never join two reads across a video gap.
                        if self.latest and received - self.latest[1] > FRESH_FOR:
                            self._reset(STALE, self.layout)
                        self.latest = (packet, received)
                        self.changed.notify_all()
                    conn.send("ok")
        except (ConnectionClosed, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            pass
        finally:
            self.close()

    def close(self):
        with self.changed:
            if self.closed:
                return
            self.closed = True
            self._reset(CLOSED)
            client, self.client = self.client, None
        self.server.shutdown()
        if client is not None:
            # The GUI must not wait for the browser's close handshake.
            Thread(target=client.close, name="Close tab share", daemon=True).start()

    def frames(self, stop):
        """Invalidate before every new crop, reconnection, or gap in video."""
        generation, last = -1, None
        while not stop.is_set():
            with self.changed:
                self.changed.wait_for(lambda: self.closed or generation != self.generation
                                      or last is not self.latest, .2)
                if self.closed or stop.is_set():
                    return
                now = time.monotonic()
                if self.client is None and now - self.started > 180:
                    self.close()
                    return
                if self.latest and now - self.latest[1] > FRESH_FOR:
                    self._reset(STALE, self.layout)
                if generation != self.generation:
                    generation, last = self.generation, None
                    result = None, self.status
                elif self.latest and last is not self.latest:
                    last = self.latest
                    result = last[0], ""
                else:
                    continue
            yield result
