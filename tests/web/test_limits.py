import pytest

from vezina.web.limits import RateLimit


def test_a_rate_limit_refills_per_key():
    limit = RateLimit(2, 1.0)
    assert limit.wait("a", 0.0) is None and limit.wait("a", 0.0) is None
    assert limit.wait("a", 0.0) == pytest.approx(1.0)
    assert limit.wait("b", 0.0) is None
    assert limit.wait("a", 1.0) is None


def test_a_rate_limit_forgets_full_buckets_when_it_holds_many(monkeypatch):
    monkeypatch.setattr("vezina.web.limits.MAX_KEYS", 2)
    limit = RateLimit(1, 1.0)
    limit.wait("a", 0.0)
    limit.wait("b", 0.0)
    limit.wait("c", 5.0)  # a and b are full again
    assert set(limit._buckets) == {"c"}
