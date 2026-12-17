"""NDL slow answers and repeated 429s (measured 7 December 2026).

Offline: httpx is mocked. Some queries NDL has not answered recently take 33 to
36 seconds, past the old 30-second timeout; the same query repeated is immediate.
NDL also answers 429 to about a quarter of requests with no Retry-After.
Covers: the read timeout is 60 s; one read timeout is retried once and no more;
a second 429 buys a longer backoff; never more than MAX_ATTEMPTS sends; a
connection failure is not retried.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from bibliograph.sources.ndl import server as S


@pytest.fixture
def ndl(monkeypatch):
    box = {"calls": 0, "script": [], "timeouts": [], "slept": []}

    def handler(req):
        step = box["script"][min(box["calls"], len(box["script"]) - 1)]
        box["calls"] += 1
        if isinstance(step, Exception):
            raise step
        return httpx.Response(step, text="<ok/>")
    orig = httpx.AsyncClient.__init__

    def init(self, *a, **k):
        box["timeouts"].append(k.get("timeout"))
        k["transport"] = httpx.MockTransport(handler)
        orig(self, *a, **k)

    async def fake_sleep(s, *a):
        box["slept"].append(s)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    monkeypatch.setattr(S.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(S, "MIN_REQUEST_INTERVAL", 0)
    monkeypatch.setattr(S, "_last_request_at", 0.0)
    return box


def _run():
    return asyncio.run(S._sru_request({"query": "x"}))


def test_read_timeout_is_sixty_seconds_and_connect_is_shorter(ndl):
    ndl["script"] = [200]
    _run()
    t = ndl["timeouts"][0]
    assert t.read == 60.0 and t.connect == 15.0


def test_one_read_timeout_is_retried(ndl):
    ndl["script"] = [httpx.ReadTimeout("slow"), 200]
    assert _run() == "<ok/>" and ndl["calls"] == 2


def test_a_second_read_timeout_is_reported_not_pressed(ndl):
    ndl["script"] = [httpx.ReadTimeout("slow")]
    with pytest.raises(httpx.ReadTimeout):
        _run()
    assert ndl["calls"] == 2
    assert S._error_diag(httpx.ReadTimeout("slow"))["code"] == "TRANSPORT_ERROR"


def test_a_connection_failure_is_not_retried(ndl):
    ndl["script"] = [httpx.ConnectError("down")]
    with pytest.raises(httpx.ConnectError):
        _run()
    assert ndl["calls"] == 1


def test_two_429s_then_an_answer(ndl):
    ndl["script"] = [429, 429, 200]
    assert _run() == "<ok/>" and ndl["calls"] == 3
    assert ndl["slept"] == [S.BACKOFF_SECONDS, S.SECOND_BACKOFF_SECONDS]


def test_three_429s_give_up_as_rate_limited(ndl):
    ndl["script"] = [429]
    with pytest.raises(httpx.HTTPStatusError) as e:
        _run()
    assert ndl["calls"] == S.MAX_ATTEMPTS == 3
    assert S._error_diag(e.value)["code"] == "RATE_LIMITED"


def test_timeout_then_429_then_answer_stays_inside_the_cap(ndl):
    ndl["script"] = [httpx.ReadTimeout("slow"), 429, 200]
    assert _run() == "<ok/>" and ndl["calls"] == 3


def test_the_lock_is_free_after_a_failure(ndl):
    ndl["script"] = [httpx.ReadTimeout("slow")]
    with pytest.raises(httpx.ReadTimeout):
        _run()
    assert not S._rate_lock.locked()
