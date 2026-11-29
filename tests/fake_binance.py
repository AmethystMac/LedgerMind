"""Test helper: a fake Binance REST server on localhost (fixtures in conftest.py).

The fake runs the stdlib ``http.server`` in a background thread, so the real HTTP client code
(ccxt over aiohttp) is exercised end to end without touching the network. Each test scripts the
replies it wants per path; anything unscripted gets a 404 so a missing reply is obvious.
"""

import json
import socket
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> Any:
    """Load ``tests/fixtures/<name>`` as JSON."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Reply:
    status: int = 200
    body: str = "{}"
    headers: dict[str, str] = field(default_factory=dict)
    delay_seconds: float = 0.0


@dataclass(frozen=True)
class SeenRequest:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    raw_query: str = ""  # exactly as sent, e.g. to check a request signature


class FakeBinance:
    """Scripted replies per path, plus a record of every request received."""

    def __init__(self) -> None:
        self._replies: dict[str, deque[Reply]] = {}
        self._lock = threading.Lock()
        self.requests: list[SeenRequest] = []
        self.base_url = ""

    def reply(
        self,
        path: str,
        body: Any = None,
        *,
        fixture: str | None = None,
        status: int = 200,
        headers: dict[str, str] | None = None,
        raw: str | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        """Queue one reply for ``path`` (e.g. ``/api/v3/exchangeInfo``)."""
        if raw is not None:
            text = raw
        elif fixture is not None:
            text = json.dumps(load_fixture(fixture))
        else:
            text = json.dumps(body if body is not None else {})
        reply = Reply(status, text, dict(headers or {}), delay_seconds)
        with self._lock:
            self._replies.setdefault(path, deque()).append(reply)

    def requests_to(self, path: str) -> list[SeenRequest]:
        return [r for r in self.requests if r.path == path]

    def _next(self, path: str) -> Reply:
        with self._lock:
            queue = self._replies.get(path)
            if queue:
                return queue.popleft()
        return Reply(404, json.dumps({"code": -1, "msg": f"fake: no reply scripted for {path}"}))

    def _record(self, request: SeenRequest) -> None:
        with self._lock:
            self.requests.append(request)


def _handler_for(fake: FakeBinance) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            query = {key: values[-1] for key, values in parse_qs(parts.query).items()}
            headers = {key.lower(): value for key, value in self.headers.items()}
            fake._record(SeenRequest("GET", parts.path, query, headers, parts.query))
            reply = fake._next(parts.path)
            if reply.delay_seconds:
                time.sleep(reply.delay_seconds)
            data = reply.body.encode("utf-8")
            try:
                self.send_response(reply.status)
                content_type = "application/json" if reply.body[:1] in "{[" else "text/html"
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                for key, value in reply.headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the client gave up (timeout tests)

        def log_message(self, format: str, *args: Any) -> None:
            pass  # keep test output quiet

    return Handler


@contextmanager
def serve() -> Iterator[FakeBinance]:
    """Run a fake Binance on a free localhost port until the block ends."""
    fake = FakeBinance()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(fake))
    server.daemon_threads = True
    host, port = server.server_address[:2]
    fake.base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


def closed_port_url() -> str:
    """A localhost URL nothing listens on, for connection-refused tests."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"
