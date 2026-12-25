"""Unit tests for the per-visitor limit on /chat."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import backend.main as main
from backend.config import get_settings
from backend.rate_limit import (
    FirestoreCounter,
    RateLimiter,
    RateLimitExceeded,
    Slot,
    Window,
    visitor_id,
)

HOUR = 3600
DAY = 86400


class Clock:
    def __init__(self) -> None:
        self.now = float(DAY * 20_000)  # midnight UTC

    def __call__(self) -> float:
        return self.now


class FakeShared:
    """Stands in for Firestore: one set of counts seen by every instance."""

    def __init__(self) -> None:
        self.counts = {}
        self.calls = 0

    async def increment(self, slots):
        self.calls += 1
        for s in slots:
            self.counts[s.key] = self.counts.get(s.key, 0) + 1
        return [self.counts[s.key] for s in slots]


def make_limiter(per_hour=2, per_day=100, shared=None, clock=None) -> RateLimiter:
    return RateLimiter(
        [Window("hour", HOUR, per_hour), Window("day", DAY, per_day)],
        shared=shared,
        clock=clock or Clock(),
    )


# --- RateLimiter ---


@pytest.mark.asyncio
async def test_blocks_after_the_limit_and_says_when_to_return():
    clock = Clock()
    limiter = make_limiter(per_hour=2, clock=clock)
    await limiter.check("a")
    await limiter.check("a")
    clock.now += 48 * 60
    with pytest.raises(RateLimitExceeded) as exc:
        await limiter.check("a")
    assert exc.value.retry_after == 12 * 60
    assert "2 questions per hour" in str(exc.value)
    assert "about 12 minutes" in str(exc.value)


@pytest.mark.asyncio
async def test_visitors_are_counted_separately():
    limiter = make_limiter(per_hour=1)
    await limiter.check("a")
    await limiter.check("b")
    with pytest.raises(RateLimitExceeded):
        await limiter.check("a")


@pytest.mark.asyncio
async def test_hourly_limit_resets_but_daily_limit_holds():
    clock = Clock()
    limiter = make_limiter(per_hour=2, per_day=3, clock=clock)
    await limiter.check("a")
    await limiter.check("a")
    clock.now += HOUR
    await limiter.check("a")
    with pytest.raises(RateLimitExceeded) as exc:
        await limiter.check("a")
    assert exc.value.window.name == "day"
    assert "about 23 hours" in str(exc.value)
    clock.now += DAY
    await limiter.check("a")


@pytest.mark.asyncio
async def test_refused_questions_do_not_use_up_the_day():
    clock = Clock()
    limiter = make_limiter(per_hour=1, per_day=2, clock=clock)
    await limiter.check("a")
    for _ in range(10):
        with pytest.raises(RateLimitExceeded):
            await limiter.check("a")
    clock.now += HOUR
    await limiter.check("a")


@pytest.mark.asyncio
async def test_zero_switches_a_limit_off():
    limiter = make_limiter(per_hour=0, per_day=0)
    for _ in range(500):
        await limiter.check("a")


@pytest.mark.asyncio
async def test_limit_holds_across_instances():
    shared, clock = FakeShared(), Clock()
    instances = [make_limiter(per_hour=4, shared=shared, clock=clock) for _ in range(3)]
    allowed = 0
    for i in range(12):
        try:
            await instances[i % 3].check("a")
            allowed += 1
        except RateLimitExceeded:
            pass
    assert allowed == 4


@pytest.mark.asyncio
async def test_a_new_instance_picks_up_the_existing_count():
    shared, clock = FakeShared(), Clock()
    await make_limiter(per_hour=1, shared=shared, clock=clock).check("a")
    with pytest.raises(RateLimitExceeded):
        await make_limiter(per_hour=1, shared=shared, clock=clock).check("a")


@pytest.mark.asyncio
async def test_known_offender_is_refused_without_another_shared_write():
    shared = FakeShared()
    limiter = make_limiter(per_hour=1, shared=shared)
    await limiter.check("a")
    for _ in range(50):
        with pytest.raises(RateLimitExceeded):
            await limiter.check("a")
    assert shared.calls == 1


@pytest.mark.asyncio
async def test_still_limits_when_the_shared_store_is_down(caplog):
    shared = SimpleNamespace(increment=AsyncMock(side_effect=RuntimeError("down")))
    limiter = make_limiter(per_hour=2, shared=shared)
    await limiter.check("a")
    await limiter.check("a")
    with pytest.raises(RateLimitExceeded):
        await limiter.check("a")
    assert "Shared rate limit unavailable" in caplog.text


@pytest.mark.asyncio
async def test_local_counts_stay_bounded():
    with patch("backend.rate_limit.MAX_LOCAL_KEYS", 10):
        limiter = make_limiter()
        for i in range(100):
            await limiter.check("visitor-%d" % i)
    assert len(limiter._local) <= 12


# --- FirestoreCounter ---


@pytest.mark.asyncio
async def test_firestore_counter_increments_atomically_and_sets_expiry():
    """Uses the real client library, with only the network call replaced."""
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore
    from google.cloud.firestore_v1.types import CommitResponse, Value, WriteResult

    client = firestore.AsyncClient(project="test", credentials=AnonymousCredentials())
    commit = AsyncMock(
        return_value=CommitResponse(
            write_results=[
                WriteResult(transform_results=[Value(integer_value=3)]),
                WriteResult(transform_results=[Value(integer_value=7)]),
            ]
        )
    )
    client._firestore_api_internal = SimpleNamespace(commit=commit)

    counts = await FirestoreCounter(client).increment([Slot("hour-1-a", 3600), Slot("day-1-a", 86400)])

    assert counts == [3, 7]
    commit.assert_awaited_once()
    writes = commit.await_args.kwargs["request"]["writes"]
    assert [w.update.name.rsplit("/", 2)[1:] for w in writes] == [
        ["rate_limits", "hour-1-a"],
        ["rate_limits", "day-1-a"],
    ]
    for write, expiry in zip(writes, (3600, 86400)):
        assert write.update.fields["expires_at"].timestamp_value.timestamp() == expiry
        [transform] = write.update_transforms
        assert transform.field_path == "count"
        assert transform.increment.integer_value == 1


# --- visitor_id ---


def make_request(peer="10.0.0.1", forwarded=()) -> Request:
    return Request(
        {
            "type": "http",
            "client": (peer, 1234),
            "headers": [(b"x-forwarded-for", f.encode()) for f in forwarded],
        }
    )


def test_spoofed_forwarded_entries_are_ignored():
    real = visitor_id(make_request(forwarded=["203.0.113.9"]), 1)
    assert visitor_id(make_request(forwarded=["1.2.3.4, 203.0.113.9"]), 1) == real
    assert visitor_id(make_request(forwarded=["1.2.3.4", "203.0.113.9"]), 1) == real
    assert visitor_id(make_request(forwarded=["203.0.113.10"]), 1) != real


def test_forwarded_header_is_ignored_without_a_trusted_proxy():
    assert visitor_id(make_request(forwarded=["1.2.3.4"]), 0) == visitor_id(make_request(), 0)


def test_two_hops_skips_the_load_balancer():
    direct = visitor_id(make_request(forwarded=["203.0.113.9"]), 1)
    assert visitor_id(make_request(forwarded=["6.6.6.6, 203.0.113.9, 35.0.0.1"]), 2) == direct


def test_ipv6_addresses_in_one_network_are_one_visitor():
    a = visitor_id(make_request(peer="2001:db8:1:2::1"), 0)
    assert visitor_id(make_request(peer="2001:db8:1:2:ffff::9"), 0) == a
    assert visitor_id(make_request(peer="2001:db8:1:3::1"), 0) != a


def test_visitor_id_does_not_contain_the_address():
    assert "203.0.113.9" not in visitor_id(make_request(peer="203.0.113.9"), 0)


# --- /chat ---


@pytest.fixture
def client():
    meta = SimpleNamespace(
        total_sources=0, included_sources=0, excluded_sources=0, chars_used=0, chars_budget=0
    )
    state = main.app.state
    state.settings = SimpleNamespace(trusted_proxy_hops=1)
    state.index = state.anthropic_client = state.bm25_index = state.knowledge_graph = None
    state.rate_limiter = make_limiter(per_hour=2)
    with patch.object(main, "answer_question", AsyncMock(return_value=("hi", [], meta))) as answer:
        # Not used as a context manager, so the lifespan (live clients) never runs.
        c = TestClient(main.app)
        c.answer = answer
        yield c


def ask(client, ip="203.0.113.9", question="q"):
    return client.post("/chat", json={"question": question}, headers={"X-Forwarded-For": ip})


def test_chat_returns_429_without_spending_credit(client):
    assert [ask(client).status_code for _ in range(2)] == [200, 200]
    resp = ask(client)
    assert resp.status_code == 429
    assert "limit of 2 questions per hour" in resp.json()["detail"]
    assert 1 <= int(resp.headers["Retry-After"]) <= HOUR
    assert client.answer.await_count == 2
    assert ask(client, ip="203.0.113.10").status_code == 200


def test_invalid_questions_do_not_count(client):
    for _ in range(5):
        assert ask(client, question="").status_code == 422
    assert ask(client).status_code == 200


# --- settings ---


def test_settings_defaults_and_validation():
    env = {"PINECONE_API_KEY": "x", "ANTHROPIC_API_KEY": "x"}
    with patch.dict("os.environ", env, clear=True):
        s = get_settings()
        assert (s.rate_limit_per_hour, s.rate_limit_per_day) == (20, 50)
        assert (s.rate_limit_store, s.trusted_proxy_hops) == ("memory", 0)
    with patch.dict("os.environ", {**env, "RATE_LIMIT_STORE": "redis"}, clear=True):
        with pytest.raises(RuntimeError, match="RATE_LIMIT_STORE"):
            get_settings()
