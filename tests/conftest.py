import pytest

import god_help_tradebot.news as news
import god_help_tradebot.worldnews as worldnews


@pytest.fixture(autouse=True)
def _reset_news_sources():
    """News source backoffs and the market-news cache are process-global; isolate every test."""
    def reset():
        news._SOURCE_STATE.update(av_blocked_until=0.0, rss_blocked_until=0.0)
        worldnews._cache.update(at=0.0, report=None)

    reset()
    yield
    reset()
