"""Hard-to-reach operational branches."""

import pytest
from django.core.cache import cache

from operations import api as api_module
from operations import views as views_module

pytestmark = pytest.mark.django_db


class TestApiRateLimiting:
    def test_the_counter_resets_after_the_window(self, monkeypatch, settings):
        settings.API_RATE_LIMIT_PER_MINUTE = 1
        cache.clear()
        clock = {"now": 1000.0}
        monkeypatch.setattr("operations.throttling.time.time", lambda: clock["now"])

        limited, _retry = api_module._rate_limited("k")
        assert not limited
        limited, _retry = api_module._rate_limited("k")
        assert limited

        # Next fixed window (60s buckets).
        clock["now"] = 1060.0
        limited, _retry = api_module._rate_limited("k")
        assert not limited
        cache.clear()


class TestReadinessEdges:
    def test_a_missing_channel_layer_is_not_ready(self, client, monkeypatch):
        monkeypatch.setattr(views_module, "get_channel_layer", lambda: None)
        response = client.get("/readyz")
        assert response.status_code == 503
        assert response.json()["checks"]["channel_layer"] is False
