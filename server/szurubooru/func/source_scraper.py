"""
Scrapes queued source URLs in the background, one request at a time, pacing
requests per site and backing off when a site pushes back.
"""

import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from szurubooru import config, db, model
from szurubooru.func import source_providers, util

logger = logging.getLogger(__name__)

_MAX_ATTEMPTS = 3
_RETRY_DELAY = timedelta(hours=1)  # quadruples with every attempt
_CLAIM_DURATION = timedelta(minutes=10)
_BASE_COOLDOWN = 15 * 60
_MAX_COOLDOWN = 24 * 60 * 60
_IDLE_SLEEP = 1


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _source_lines(source: Optional[str]) -> List[str]:
    return [line.strip() for line in (source or "").split("\n") if line.strip()]


def enqueue(sources: Iterable[Optional[str]]) -> None:
    """
    Queue the supported URLs found in the given `Post.source` values, to be
    scraped in the order given. URLs that are queued or scraped already are
    left alone.
    """
    refs = {}
    for source in sources:
        for line in _source_lines(source):
            ref = source_providers.parse_url(line)
            if ref:
                refs.setdefault(ref.key, ref)
    if not refs:
        return

    now = _utcnow()
    rows = [
        {
            "key": ref.key,
            "provider": ref.provider,
            "url": ref.url,
            "status": model.SourceScrape.STATUS_PENDING,
            "attempts": 0,
            # the queue is worked oldest first, so this preserves the order
            "next_attempt_time": now - timedelta(microseconds=age),
        }
        for age, ref in zip(range(len(refs), 0, -1), refs.values())
    ]
    # concurrent inserts must lock keys in the same order to not deadlock
    rows.sort(key=lambda row: row["key"])
    for chunk in util.chunks(rows, 1000):
        db.session.execute(
            postgresql.insert(model.SourceScrape.__table__)
            .values(chunk)
            .on_conflict_do_nothing()
        )


def enqueue_all_posts() -> None:
    """
    Queue the sources of posts that predate scraping, newest posts first.
    """
    query = (
        db.session.query(model.Post.source)
        .filter(model.Post.source != None)  # noqa: E711
        .order_by(model.Post.creation_time.desc(), model.Post.post_id.desc())
    )
    enqueue([source for (source,) in query])


def retry_failed() -> int:
    """Requeue everything that was given up on."""
    return (
        db.session.query(model.SourceScrape)
        .filter(
            model.SourceScrape.status.in_(
                [
                    model.SourceScrape.STATUS_FAILED,
                    model.SourceScrape.STATUS_UNAVAILABLE,
                ]
            )
        )
        .update(
            {
                "status": model.SourceScrape.STATUS_PENDING,
                "attempts": 0,
                "next_attempt_time": _utcnow(),
            },
            synchronize_session=False,
        )
    )


def get_progress() -> List[Dict[str, Any]]:
    """Summarize the queue for each site that has anything in it."""
    scrape = model.SourceScrape
    query = db.session.query(
        scrape.provider,
        scrape.status,
        sa.func.count(),
        sa.func.count(scrape.error),
        sa.func.max(scrape.scraped_time),
    ).group_by(scrape.provider, scrape.status)

    ret: Dict[str, Dict[str, Any]] = {}
    for provider, status, count, errors, scraped_time in query:
        item = ret.setdefault(
            provider,
            {
                "provider": provider,
                "pending": 0,
                "done": 0,
                "unavailable": 0,
                "failed": 0,
                "retrying": 0,  # pending, but the last try went wrong
                "lastScrapedTime": None,
                "secondsLeft": 0,
            },
        )
        item[status] = count
        if status == scrape.STATUS_PENDING:
            item["retrying"] = errors
            # ignores retry delays and pauses, so it's a lower bound
            intervals = config.config["source_scraping"]["intervals"]
            item["secondsLeft"] = count * float(intervals[provider]) * 1.25
        if scraped_time:
            item["lastScrapedTime"] = max(
                scraped_time, item["lastScrapedTime"] or scraped_time
            )
    return [ret[provider] for provider in sorted(ret)]


def get_details(source: Optional[str]) -> List[Dict[str, Any]]:
    """Describe each line of a `Post.source` value."""
    lines = _source_lines(source)
    refs = [source_providers.parse_url(line) for line in lines]
    keys = [ref.key for ref in refs if ref]
    rows = {}
    if keys:
        rows = {
            row.key: row
            for row in db.session.query(model.SourceScrape).filter(
                model.SourceScrape.key.in_(keys)
            )
        }

    ret = []
    for line, ref in zip(lines, refs):
        row = rows.get(ref.key) if ref else None
        if row:
            status = row.status
        else:
            status = model.SourceScrape.STATUS_PENDING if ref else None
        ret.append(
            {
                "url": line,
                "provider": ref.provider if ref else None,
                "status": status,
                "title": row.title if row else None,
                "description": row.description if row else None,
                "publishedTime": row.published_time if row else None,
                "scrapedTime": row.scraped_time if row else None,
            }
        )
    return ret


class Throttle:
    """Keeps track of when each site may be contacted next."""

    def __init__(self) -> None:
        self._ready_time: Dict[str, float] = {}
        self._strikes: Dict[str, int] = {}

    def ready(self) -> List[str]:
        now = time.monotonic()
        return [
            provider
            for provider in source_providers.PROVIDERS
            if self._ready_time.get(provider, 0) <= now
        ]

    def _wait(self, provider: str, seconds: float) -> None:
        self._ready_time[provider] = time.monotonic() + seconds

    def succeeded(self, provider: str) -> None:
        self._strikes[provider] = 0
        interval = config.config["source_scraping"]["intervals"][provider]
        # jitter, so the requests don't arrive like clockwork
        self._wait(provider, float(interval) * random.uniform(1, 1.5))

    def failed(self, provider: str) -> None:
        """An error that may or may not be the site's doing."""
        strikes = self._strikes.get(provider, 0) + 1
        if strikes < 3:
            self.succeeded(provider)
            self._strikes[provider] = strikes
        else:
            self.blocked(provider)

    def blocked(
        self, provider: str, retry_after: Optional[float] = None
    ) -> None:
        strikes = self._strikes.get(provider, 0) + 1
        self._strikes[provider] = strikes
        cooldown = min(
            _BASE_COOLDOWN * 2 ** min(strikes - 1, 10), _MAX_COOLDOWN
        )
        cooldown = max(cooldown, retry_after or 0)
        logger.warning(
            "Pausing %s scraping for %d seconds.", provider, cooldown
        )
        self._wait(provider, cooldown)


def process_one(throttle: Throttle) -> bool:
    """
    Scrape one of the due URLs among the sites that can be contacted now:
    one that was never tried if there is any, else a retry; either way the
    longest waiting one. Returns False if there was nothing to do.
    """
    providers = throttle.ready()
    if not providers:
        return False
    now = _utcnow()
    row = (
        db.session.query(model.SourceScrape)
        .filter(model.SourceScrape.status == model.SourceScrape.STATUS_PENDING)
        .filter(model.SourceScrape.provider.in_(providers))
        .filter(model.SourceScrape.next_attempt_time <= now)
        .order_by(
            # every try that didn't work out leaves an error behind
            model.SourceScrape.error.isnot(None),
            model.SourceScrape.next_attempt_time,
        )
        .with_for_update(skip_locked=True)
        .first()
    )
    if not row:
        db.session.rollback()
        return False

    key, provider, url = row.key, row.provider, row.url
    # claim the row, so that no transaction stays open during the request
    row.next_attempt_time = now + _CLAIM_DURATION
    db.session.commit()

    changes: Dict[str, Any] = {}
    try:
        ref = source_providers.parse_url(url)
        if not ref:
            raise source_providers.UnavailableError("Unsupported URL.")
        result = source_providers.fetch(provider, ref.ident)
    except source_providers.UnavailableError as ex:
        throttle.succeeded(provider)
        changes = {
            "status": model.SourceScrape.STATUS_UNAVAILABLE,
            "scraped_time": _utcnow(),
            "error": str(ex),
        }
    except source_providers.RateLimitedError as ex:
        # not the URL's fault, so it doesn't count as an attempt
        throttle.blocked(provider, ex.retry_after)
        changes = {"next_attempt_time": _utcnow(), "error": str(ex)}
    except Exception as ex:
        logger.warning("Could not scrape %s: %s", url, ex)
        not_found = isinstance(ex, source_providers.MaybeUnavailableError)
        if not_found:
            throttle.succeeded(provider)  # the site is working fine
        else:
            throttle.failed(provider)
        row = db.session.get(model.SourceScrape, key)
        attempts = row.attempts + 1
        changes = {
            "attempts": attempts,
            "next_attempt_time": _utcnow()
            + _RETRY_DELAY * 4 ** (attempts - 1),
            "error": str(ex),
        }
        if attempts >= _MAX_ATTEMPTS:
            changes["status"] = model.SourceScrape.STATUS_FAILED
            if not_found:
                changes["status"] = model.SourceScrape.STATUS_UNAVAILABLE
                changes["scraped_time"] = _utcnow()
    else:
        throttle.succeeded(provider)
        changes = {
            "status": model.SourceScrape.STATUS_DONE,
            "title": result.title,
            "description": result.description,
            "published_time": result.published_time,
            "scraped_time": _utcnow(),
            "error": None,
        }
        logger.info("Scraped %s", url)

    db.session.query(model.SourceScrape).filter(
        model.SourceScrape.key == key
    ).update(changes, synchronize_session=False)
    db.session.commit()
    return True


def run() -> None:
    """Scrape forever. Meant to run in a background thread."""
    throttle = Throttle()
    backfilled = False
    while True:
        busy = False
        try:
            if not backfilled:
                enqueue_all_posts()
                db.session.commit()
                backfilled = True
            busy = process_one(throttle)
        except Exception as ex:
            logger.exception(ex)
            db.session.rollback()
            time.sleep(60)
        finally:
            db.session.remove()
        if not busy:
            time.sleep(_IDLE_SLEEP)
