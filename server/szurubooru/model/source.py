import sqlalchemy as sa

from szurubooru.model.base import Base


class SourceScrape(Base):
    """
    Text scraped from a source URL, which is also the queue of URLs waiting
    to be scraped. Keyed by the canonical form of the URL rather than by post:
    posts often share a source (e.g. a tweet with several images), and
    `Post.source` remains the only record of which post has which sources.
    """

    __tablename__ = "source_scrape"

    STATUS_PENDING = "pending"
    STATUS_DONE = "done"
    STATUS_UNAVAILABLE = "unavailable"  # deleted, private, paywalled
    STATUS_FAILED = "failed"  # gave up after repeated errors

    key = sa.Column("key", sa.Unicode(512), primary_key=True)
    provider = sa.Column("provider", sa.Unicode(32), nullable=False)
    url = sa.Column("url", sa.Unicode(2048), nullable=False)
    status = sa.Column("status", sa.Unicode(32), nullable=False)
    title = sa.Column("title", sa.UnicodeText)
    description = sa.Column("description", sa.UnicodeText)
    # when the post behind the URL was published
    published_time = sa.Column("published_time", sa.DateTime)
    attempts = sa.Column("attempts", sa.Integer, nullable=False)
    next_attempt_time = sa.Column(
        "next_attempt_time", sa.DateTime, nullable=False
    )
    scraped_time = sa.Column("scraped_time", sa.DateTime)
    error = sa.Column("error", sa.UnicodeText)


sa.Index(
    "ix_source_scrape_queue",
    SourceScrape.status,
    SourceScrape.provider,
    SourceScrape.next_attempt_time,
)
