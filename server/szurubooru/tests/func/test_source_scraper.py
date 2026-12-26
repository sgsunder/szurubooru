from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from szurubooru import db, model
from szurubooru.func import posts, source_providers, source_scraper

URL = "https://x.com/jack/status/20"


@pytest.fixture(autouse=True)
def inject_config(config_injector):
    config_injector(
        {
            "source_scraping": {
                "intervals": {
                    name: 60 for name in source_providers.PROVIDERS
                }
            }
        }
    )


def _fetch(**kwargs):
    return patch("szurubooru.func.source_providers.fetch", **kwargs)


def _row():
    db.session.expire_all()
    return db.session.query(model.SourceScrape).one()


def test_enqueue_deduplicates(postgres_session):
    source_scraper.enqueue(
        [URL + "\nhttp://example.com", "https://twitter.com/a/status/20"]
    )
    source_scraper.enqueue([URL, None])
    assert _row().key == "twitter:20"


def test_updating_post_source_enqueues(postgres_session):
    posts.update_post_source(model.Post(), URL)
    assert _row().status == "pending"


def test_scraping(postgres_session):
    source = URL + "\nhttp://example.com"
    source_scraper.enqueue([source])
    assert [x["status"] for x in source_scraper.get_details(source)] == [
        "pending",
        None,
    ]
    throttle = source_scraper.Throttle()
    with _fetch(return_value=source_providers.ScrapeResult(None, "text")):
        assert source_scraper.process_one(throttle)
    details = source_scraper.get_details(source)[0]
    assert details["status"] == "done"
    assert details["description"] == "text"
    assert details["scrapedTime"]


def test_scraping_paces_requests(postgres_session):
    source_scraper.enqueue([URL, "https://x.com/jack/status/21"])
    throttle = source_scraper.Throttle()
    with _fetch(return_value=source_providers.ScrapeResult(None, "text")):
        assert source_scraper.process_one(throttle)
        assert not source_scraper.process_one(throttle)
    assert "twitter" not in throttle.ready()
    assert "pixiv" in throttle.ready()


def test_scraping_unavailable(postgres_session):
    source_scraper.enqueue([URL])
    with _fetch(side_effect=source_providers.UnavailableError("gone")):
        source_scraper.process_one(source_scraper.Throttle())
    assert _row().status == "unavailable"
    assert source_scraper.retry_failed() == 1
    assert _row().status == "pending"


def test_rate_limit_does_not_count_as_attempt(postgres_session):
    source_scraper.enqueue([URL])
    throttle = source_scraper.Throttle()
    with _fetch(side_effect=source_providers.RateLimitedError("429")):
        source_scraper.process_one(throttle)
    assert (_row().status, _row().attempts) == ("pending", 0)
    assert "twitter" not in throttle.ready()


def test_errors_are_retried_later_then_given_up(postgres_session):
    source_scraper.enqueue([URL])
    for attempt in range(1, 4):
        with _fetch(side_effect=source_providers.FetchError("boom")):
            assert source_scraper.process_one(source_scraper.Throttle())
        row = _row()
        assert row.attempts == attempt
        assert row.next_attempt_time > source_scraper._utcnow()
        row.next_attempt_time = source_scraper._utcnow() - timedelta(seconds=1)
        db.session.commit()
    assert _row().status == "failed"


def test_cooldown_grows_and_honors_retry_after():
    throttle = source_scraper.Throttle()
    with patch("time.monotonic", return_value=0.0):
        throttle.blocked("pixiv")
        assert throttle._ready_time["pixiv"] == 900
        throttle.blocked("pixiv")
        assert throttle._ready_time["pixiv"] == 1800
        throttle.blocked("pixiv", retry_after=100000)
        assert throttle._ready_time["pixiv"] == 100000


def test_backfilling_existing_posts(postgres_session, post_factory):
    post = post_factory()
    post.source = URL
    db.session.add(post)
    db.session.flush()
    source_scraper.enqueue_all_posts()
    assert _row().key == "twitter:20"


def test_progress(postgres_session):
    assert source_scraper.get_progress() == []
    source_scraper.enqueue(
        [URL, "https://x.com/a/status/21", "https://pixiv.net/artworks/1"]
    )
    with _fetch(return_value=source_providers.ScrapeResult(None, "text")):
        source_scraper.process_one(source_scraper.Throttle())
    progress = {x["provider"]: x for x in source_scraper.get_progress()}
    assert sum(x["done"] for x in progress.values()) == 1
    assert sum(x["pending"] for x in progress.values()) == 2
    for item in progress.values():
        assert item["secondsLeft"] == item["pending"] * 75
        assert bool(item["lastScrapedTime"]) == bool(item["done"])


def test_backfill_queues_newest_posts_first(postgres_session, post_factory):
    # IDs chosen so that neither key nor insertion order gives the answer
    for tweet, year in ((1, 2001), (3, 2003), (2, 2002)):
        post = post_factory()
        post.creation_time = datetime(year, 1, 1)
        post.source = "https://x.com/i/status/%d" % tweet
        db.session.add(post)
    db.session.flush()
    source_scraper.enqueue_all_posts()
    queue = db.session.query(model.SourceScrape.key).order_by(
        model.SourceScrape.next_attempt_time
    )
    assert [key for (key,) in queue] == [
        "twitter:3",
        "twitter:2",
        "twitter:1",
    ]


def test_not_found_is_retried_before_being_unavailable(postgres_session):
    source_scraper.enqueue([URL])
    error = source_providers.MaybeUnavailableError("HTTP 404")
    for status in ["pending", "pending", "unavailable"]:
        throttle = source_scraper.Throttle()
        with _fetch(side_effect=error):
            assert source_scraper.process_one(throttle)
        row = _row()
        assert row.status == status
        assert not throttle._strikes["twitter"]
        row.next_attempt_time = source_scraper._utcnow() - timedelta(seconds=1)
        db.session.commit()


@pytest.mark.parametrize(
    "error",
    [
        source_providers.FetchError("boom"),
        source_providers.RateLimitedError("429"),
    ],
)
def test_untried_urls_go_before_retries(postgres_session, error):
    source_scraper.enqueue([URL])
    with _fetch(side_effect=error):
        source_scraper.process_one(source_scraper.Throttle())
    # make the retry due, and longer waiting than what is added next
    row = _row()
    row.next_attempt_time = source_scraper._utcnow() - timedelta(days=1)
    db.session.commit()
    source_scraper.enqueue(["https://x.com/jack/status/21"])

    result = source_providers.ScrapeResult(None, "text")
    for expected in ("21", "20"):
        with _fetch(return_value=result) as fetch:
            assert source_scraper.process_one(source_scraper.Throttle())
        fetch.assert_called_once_with("twitter", expected)
