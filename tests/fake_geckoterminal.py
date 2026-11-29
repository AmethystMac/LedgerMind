"""Test helper: a fake GeckoTerminal API for httpx's mock transport, and a fake clock.

The fake answers with scripted replies per path (anything unscripted gets GeckoTerminal's 404),
and records every request with the fake time it arrived, so tests can check call spacing.
"""

import asyncio
import json
from collections import deque
from collections.abc import Callable
from typing import Any

import httpx

from fake_binance import load_fixture

API = "/api/v2"


def multi_path(chain: str, *addresses: str) -> str:
    return f"{API}/networks/{chain}/tokens/multi/{','.join(addresses)}"


def pools_path(chain: str, address: str) -> str:
    return f"{API}/networks/{chain}/tokens/{address}/pools"


class FakeTime:
    """A clock that only moves when something sleeps."""

    def __init__(self) -> None:
        self.current = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.current

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += seconds
        await asyncio.sleep(0)  # let other tasks run, like a real sleep


class FakeApi:
    """Scripted GeckoTerminal replies per path, and every request it received (with the time)."""

    def __init__(self, clock: FakeTime) -> None:
        self._clock = clock
        self._replies: dict[str, deque[Callable[[httpx.Request], httpx.Response]]] = {}
        self.requests: list[tuple[float, httpx.Request]] = []

    def reply(
        self,
        path: str,
        body: Any = None,
        *,
        fixture: str | None = None,
        status: int = 200,
        raw: str | None = None,
    ) -> None:
        if raw is not None:
            content = raw.encode()
        else:
            data = load_fixture(f"geckoterminal/{fixture}") if fixture else body
            content = json.dumps(data if data is not None else {}).encode()

        def answer(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, content=content, request=request)

        self._replies.setdefault(path, deque()).append(answer)

    def fail(self, path: str, error: type[httpx.TransportError]) -> None:
        def answer(request: httpx.Request) -> httpx.Response:
            raise error("fake failure", request=request)

        self._replies.setdefault(path, deque()).append(answer)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((self._clock.current, request))
        queue = self._replies.get(request.url.path)
        if queue:
            return queue.popleft()(request)
        body = json.dumps(load_fixture("geckoterminal/error_not_found.json")).encode()
        return httpx.Response(404, content=body, request=request)

    def times(self) -> list[float]:
        return [at for at, _ in self.requests]
