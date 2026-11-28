"""Shared pytest fixtures."""

from collections.abc import Iterator

import pytest

import fake_binance as fake_binance_module
from fake_binance import FakeBinance


@pytest.fixture
def fake_binance() -> Iterator[FakeBinance]:
    """A fake Binance REST server on localhost; script replies with ``.reply()``."""
    with fake_binance_module.serve() as fake:
        yield fake


@pytest.fixture
def closed_port_url() -> str:
    """A localhost URL nothing listens on."""
    return fake_binance_module.closed_port_url()
