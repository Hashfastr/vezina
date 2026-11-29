from types import SimpleNamespace

import pytest
from yarl import URL

from vezina.services.ratelimit import RetryAfterPacer, retry_after, route_key

EDIT = "PATCH /channels/7/messages/{id}"


@pytest.mark.parametrize(
    ("method", "url", "key"),
    [
        ("patch", "https://discord.com/api/v10/channels/7/messages/99", EDIT),
        ("GET", "https://discord.com/api/v10/guilds/5/members/123", "GET /guilds/5/members/{id}"),
        (
            "POST",
            "https://discord.com/api/v10/webhooks/3/tok/messages/9",
            # the token is a secret: only a digest of it is logged
            "POST /webhooks/3/{token:1a7674eb4ee7}/messages/{id}",
        ),
        (
            "POST",
            "https://discord.com/api/v10/webhooks/3/tok",
            "POST /webhooks/3/{token:1a7674eb4ee7}",
        ),
        ("DELETE", "https://discord.com/api/v10/webhooks/3", "DELETE /webhooks/3"),
        ("POST", "https://discord.com/api/v10/interactions/1/tok/callback", None),
        ("GET", "https://api-web.nhle.com/v1/schedule/now", None),
        ("GET", "https://discord.com.evil.example/api/v10/channels/7", None),
    ],
)
def test_route_key(method, url, key):
    u = URL(url)
    assert route_key(method, u.host, u.path) == key


def test_interaction_followups_keep_a_route_per_token():
    # every followup shares the application's webhook id; Discord limits them per token
    a = route_key("POST", "discord.com", "/api/v10/webhooks/111/aaaTOKEN1")
    b = route_key("POST", "discord.com", "/api/v10/webhooks/111/bbbTOKEN2")
    assert a != b
    assert a is not None and "aaaTOKEN1" not in a


def test_retry_after_prefers_the_larger_header():
    assert retry_after({"Retry-After": "5", "X-RateLimit-Reset-After": "4.85"}) == 5.0
    assert retry_after({"X-RateLimit-Reset-After": "2.5"}) == 2.5
    assert retry_after({"Retry-After": "soon"}) is None
    assert retry_after({}) is None


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_unpaced_until_a_429():
    clock = Clock()
    pacer = RetryAfterPacer(clock=clock)
    for _ in range(5):
        assert pacer.reserve(EDIT) == 0
        clock.now += 0.1


def test_429_holds_the_route_then_spaces_it():
    clock = Clock()
    pacer = RetryAfterPacer(clock=clock)
    pacer.reserve(EDIT)  # an edit goes through
    clock.now += 1.0
    pacer.reserve(EDIT)  # the next one, a second later, is rate limited
    clock.now += 0.2
    pacer.rate_limited(EDIT, 5.0)
    assert pacer.routes[EDIT].interval == pytest.approx(6.0)  # 1s gap + 5s Retry-After
    assert pacer.reserve(EDIT) == pytest.approx(5.0)  # discord.py's retry waits it out
    clock.now += 5.0
    clock.now += 0.5  # the retry succeeded; the next edit comes half a second later
    assert pacer.reserve(EDIT) == pytest.approx(5.5)  # spaced 6s after the retry
    assert pacer.reserve("GET /channels/8") == 0  # other routes unaffected


def test_global_429_holds_every_route():
    clock = Clock()
    pacer = RetryAfterPacer(clock=clock)
    pacer.rate_limited(EDIT, 3.0, is_global=True)
    assert pacer.reserve("GET /guilds/5") == pytest.approx(3.0)


def test_interval_is_capped_and_forgotten_when_idle():
    clock = Clock()
    pacer = RetryAfterPacer(clock=clock, max_interval=60, idle_forget=900)
    pacer.reserve(EDIT)
    pacer.rate_limited(EDIT, 500.0)
    assert pacer.routes[EDIT].interval == 60
    clock.now += 901
    assert pacer.reserve(EDIT) == 0
    assert pacer.routes[EDIT].interval == 0


def params(status=None, headers=None, url="https://discord.com/api/v10/channels/7/messages/1"):
    response = SimpleNamespace(status=status, headers=headers or {})
    return SimpleNamespace(method="PATCH", url=URL(url), response=response)


async def test_trace_callbacks_sleep_after_a_429():
    clock = Clock()
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        clock.now += seconds

    pacer = RetryAfterPacer(clock=clock, sleep=sleep)
    await pacer.on_request_start(None, None, params())
    await pacer.on_request_end(None, None, params(200))
    await pacer.on_request_end(None, None, params(429, {"Retry-After": "4"}))
    await pacer.on_request_start(
        None, None, params(url="https://discord.com/api/v10/channels/7/messages/2")
    )
    assert slept == [pytest.approx(4.0)]
    await pacer.on_request_end(None, None, params(429, {}))  # no Retry-After: ignored
    await pacer.on_request_start(None, None, params(url="https://example.com/x"))
    assert len(slept) == 1


def test_trace_config_registers_callbacks():
    pacer = RetryAfterPacer()
    config = pacer.trace_config()
    assert pacer.on_request_start in config.on_request_start
    assert pacer.on_request_end in config.on_request_end
