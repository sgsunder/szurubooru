"""
Recognizes source URLs of supported sites and fetches the text of the post
behind them, using the endpoints each site serves to anonymous visitors.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, NamedTuple, Optional

from szurubooru import config

_TIMEOUT = 30
_MAX_RESPONSE_SIZE = 5 * 1024 * 1024
# tweet IDs have encoded their creation time since late 2010
_TWITTER_EPOCH_MS = 1288834974657
_FIRST_TIMESTAMPED_TWEET_ID = 30_000_000_000
_SOURCE_PAUSE = 15 * 60
# when a throttling twitter source may be asked again
_paused_until: Dict[str, float] = {}


class SourceRef(NamedTuple):
    provider: str
    key: str  # equal for all spellings of a URL
    url: str
    ident: str


class ScrapeResult(NamedTuple):
    title: Optional[str]
    description: Optional[str]
    published_time: Optional[datetime] = None  # naive UTC


class FetchError(Exception):
    """Something went wrong; worth retrying later."""


class RateLimitedError(FetchError):
    """The site is throttling or blocking us; leave it alone for a while."""

    def __init__(
        self, message: str, retry_after: Optional[float] = None
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class MaybeUnavailableError(FetchError):
    """Probably nothing to get, but worth trying again."""


class NotJsonError(RateLimitedError):
    """Typically an anti-bot challenge or a login page."""


class UnavailableError(Exception):
    """There is no text to get, and retrying won't change that."""


class _TextExtractor(HTMLParser):
    _BLOCK_TAGS = {"p", "div", "li", "blockquote", "h1", "h2", "h3", "h4"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _clean_text(text: Optional[str]) -> Optional[str]:
    text = (text or "").replace("\0", "").replace("\r\n", "\n")
    return re.sub(r"\n{3,}", "\n\n", text).strip() or None


def _html_to_text(html: Optional[str]) -> Optional[str]:
    extractor = _TextExtractor()
    extractor.feed(html or "")
    extractor.close()
    return _clean_text("".join(extractor.parts))


def _parse_time(text: Optional[str]) -> Optional[datetime]:
    """Parse an ISO 8601 time; a bad one isn't worth failing over."""
    try:
        ret = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if ret.tzinfo:
        ret = ret.astimezone(timezone.utc).replace(tzinfo=None)
    return ret


def _tweet_time(ident: str, html: str) -> Optional[datetime]:
    if int(ident) >= _FIRST_TIMESTAMPED_TWEET_ID:
        millis = (int(ident) >> 22) + _TWITTER_EPOCH_MS
        return datetime.fromtimestamp(millis / 1000, timezone.utc).replace(
            tzinfo=None
        )
    # older ones only have the date shown by the embed
    match = re.search(r">(\w+ \d{1,2}, \d{4})</a>\s*</blockquote>", html)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%B %d, %Y")
    except ValueError:
        return None


def _get_json(url: str, referer: Optional[str] = None) -> Any:
    request = urllib.request.Request(url)
    user_agent = (
        config.config["source_scraping"]["user_agent"]
        or config.config["user_agent"]
    )
    if user_agent:
        request.add_header("User-Agent", user_agent)
    request.add_header("Accept", "application/json")
    if referer:
        request.add_header("Referer", referer)

    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as handle:
            body = handle.read(_MAX_RESPONSE_SIZE)
    except urllib.error.HTTPError as ex:
        raise _map_http_error(ex) from ex
    except OSError as ex:
        raise FetchError("Request failed: %s" % ex) from ex

    try:
        return json.loads(body)
    except ValueError as ex:
        raise NotJsonError("Response is not JSON.") from ex


def _map_http_error(ex: urllib.error.HTTPError) -> Exception:
    message = "HTTP %d" % ex.code
    headers = ex.headers or {}
    if ex.code == 429:
        try:
            retry_after = float(headers.get("Retry-After"))
        except (TypeError, ValueError):
            retry_after = None
        return RateLimitedError(message, retry_after)
    if ex.code in (401, 403):
        # a JSON 403 is about this post; anything else is about us
        is_json = "json" in (headers.get("Content-Type") or "")
        if is_json and not headers.get("cf-mitigated"):
            return UnavailableError(message)
        return RateLimitedError(message)
    if ex.code in (404, 410):
        return UnavailableError(message)
    return FetchError(message)


def _mirror_result(ident: str, text: Any, epoch: Any) -> ScrapeResult:
    published_time = _tweet_time(ident, "")
    if not published_time and epoch:
        published_time = datetime.fromtimestamp(epoch, timezone.utc).replace(
            tzinfo=None
        )
    return ScrapeResult(None, _clean_text(text), published_time)


def _fetch_fxtwitter(ident: str) -> ScrapeResult:
    try:
        data = _get_json("https://api.fxtwitter.com/status/%s" % ident)
    except UnavailableError as ex:
        # it intermittently fails to find age restricted posts
        if str(ex) == "HTTP 404":
            raise MaybeUnavailableError(str(ex)) from ex
        raise
    tweet = data["tweet"]
    return _mirror_result(ident, tweet["text"], tweet.get("created_timestamp"))


def _fetch_vxtwitter(ident: str) -> ScrapeResult:
    try:
        data = _get_json("https://api.vxtwitter.com/i/status/%s" % ident)
    except UnavailableError as ex:
        if str(ex) == "HTTP 404":
            raise MaybeUnavailableError(str(ex)) from ex
        raise
    except NotJsonError as ex:
        # it serves an ordinary web page for tweets it can't find
        raise MaybeUnavailableError(str(ex)) from ex
    return _mirror_result(ident, data["text"], data.get("date_epoch"))


def _fetch_twitter_embed(ident: str) -> ScrapeResult:
    # the official embed API; long posts come back truncated
    query = urllib.parse.urlencode(
        {
            "url": "https://x.com/i/status/%s" % ident,
            "omit_script": "1",
            "dnt": "1",
        }
    )
    data = _get_json("https://publish.x.com/oembed?" + query)
    match = re.search(r"<p\b[^>]*>(.*?)</p>", data["html"], re.DOTALL)
    if not match:
        raise FetchError("Unexpected embed markup.")
    # drop the links to the attached media
    body = re.sub(
        r"<a\b[^>]*>pic\.(?:twitter|x)\.com/\w+</a>", "", match.group(1)
    )
    return ScrapeResult(
        None, _html_to_text(body), _tweet_time(ident, data["html"])
    )


def _fetch_bluesky(ident: str) -> ScrapeResult:
    actor, rkey = ident.split("/")
    api = "https://public.api.bsky.app/xrpc/"
    if not actor.startswith("did:"):
        query = urllib.parse.urlencode({"handle": actor})
        try:
            actor = _get_json(
                api + "com.atproto.identity.resolveHandle?" + query
            )["did"]
        except FetchError as ex:
            # the API answers 400 for handles that don't exist
            if str(ex) == "HTTP 400":
                raise UnavailableError("Unknown handle.") from ex
            raise
    query = urllib.parse.urlencode(
        {"uris": "at://%s/app.bsky.feed.post/%s" % (actor, rkey)}
    )
    found = _get_json(api + "app.bsky.feed.getPosts?" + query)["posts"]
    if not found:
        raise UnavailableError("Post not found.")
    record = found[0]["record"]
    return ScrapeResult(
        None,
        _clean_text(record.get("text")),
        _parse_time(record.get("createdAt")),
    )


def _fetch_pixiv(ident: str) -> ScrapeResult:
    data = _get_json(
        "https://www.pixiv.net/ajax/illust/%s" % ident,
        referer="https://www.pixiv.net/artworks/%s" % ident,
    )
    if data.get("error"):
        raise UnavailableError(data.get("message") or "Not available.")
    body = data["body"]
    return ScrapeResult(
        _clean_text(body.get("title")),
        _html_to_text(body.get("description")),
        _parse_time(body.get("createDate")),
    )


def _rich_text_to_text(document: str) -> Optional[str]:
    """Flatten a ProseMirror document."""
    parts: List[str] = []

    def walk(node: Dict[str, Any]) -> None:
        if node.get("type") == "text":
            parts.append(node.get("text", ""))
        elif node.get("type") == "hardBreak":
            parts.append("\n")
        for child in node.get("content") or []:
            walk(child)
        if node.get("type") in ("paragraph", "heading"):
            parts.append("\n")

    walk(json.loads(document))
    return _clean_text("".join(parts))


def _fetch_patreon(ident: str) -> ScrapeResult:
    data = _get_json("https://www.patreon.com/api/posts/%s" % ident)
    attributes = data["data"]["attributes"]
    title = _clean_text(attributes.get("title"))
    description = _html_to_text(attributes.get("content"))
    if not description and attributes.get("content_json_string"):
        description = _rich_text_to_text(attributes["content_json_string"])
    # locked posts expose at most a teaser
    description = description or _clean_text(attributes.get("teaser_text"))
    # a locked post still counts as scraped if it shows its title
    if not (title or description or attributes.get("current_user_can_view")):
        raise UnavailableError("Post is locked.")
    return ScrapeResult(
        title, description, _parse_time(attributes.get("published_at"))
    )


_TWITTER_SOURCES: Dict[str, Callable[[str], ScrapeResult]] = {
    "fxtwitter": _fetch_fxtwitter,
    "vxtwitter": _fetch_vxtwitter,
    "official": _fetch_twitter_embed,
}


def _fetch_twitter(ident: str) -> ScrapeResult:
    """Ask the configured sources in turn until one has the tweet."""
    errors: List[Exception] = []
    for name in config.config["source_scraping"]["twitter_sources"]:
        source = _TWITTER_SOURCES[name]
        if _paused_until.get(name, 0) > time.monotonic():
            errors.append(RateLimitedError("%s is paused." % name))
            continue
        try:
            return source(ident)
        except RateLimitedError as ex:
            pause = max(_SOURCE_PAUSE, ex.retry_after or 0)
            _paused_until[name] = time.monotonic() + pause
            errors.append(ex)
        except UnavailableError as ex:
            # twitter itself says it's gone, which settles it
            if name == "official" and str(ex) == "HTTP 404":
                raise
            errors.append(ex)
        except (FetchError, KeyError, TypeError, ValueError) as ex:
            errors.append(ex)
    raise _combine_errors(errors)


def _combine_errors(errors: List[Exception]) -> Exception:
    """Decide what a failure of every source amounts to."""
    if not errors:
        return FetchError("No twitter sources are configured.")
    if all(isinstance(ex, RateLimitedError) for ex in errors):
        return errors[-1]
    if all(isinstance(ex, UnavailableError) for ex in errors):
        return errors[-1]
    for ex in errors:
        if isinstance(ex, MaybeUnavailableError):
            return ex
    return FetchError("; ".join(str(ex) for ex in errors))


_PATTERNS = [
    (
        "twitter",
        r"(?:(?:www\.|mobile\.)?(?:twitter|x)|(?:fx|vx)twitter|fixupx)\.com",
        r"/(?:\w+|i/web)/status(?:es)?/(\d{1,20})(?:/.*)?",
    ),
    (
        "bluesky",
        r"bsky\.app",
        r"/profile/([\w.:-]{1,256})/post/(\w{1,32})/?",
    ),
    ("pixiv", r"(?:www\.)?pixiv\.net", r"/(?:en/)?(?:artworks|i)/(\d{1,20})/?"),
    # direct image links, which downloading by URL leaves in the source
    (
        "pixiv",
        r"i\.pximg\.net",
        r"/(?:.*/)?img/(?:\d+/){6}(\d{1,20})(?:[-_][^/]*)?",
    ),
    (
        "patreon",
        r"(?:www\.)?patreon\.com",
        r"/(?:[\w.-]+/)?posts/(?:[^/]*-)?(\d{1,20})/?",
    ),
]


def parse_url(url: str) -> Optional[SourceRef]:
    url = url.strip()
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None

    ident = None
    for provider, host_pattern, path_pattern in _PATTERNS:
        if re.fullmatch(host_pattern, host):
            match = re.fullmatch(path_pattern, parts.path)
            if match:
                ident = "/".join(match.groups())
                break

    # old style pixiv links carry the ID in the query
    if not ident and re.fullmatch(r"(?:www\.)?pixiv\.net", host):
        if parts.path == "/member_illust.php":
            illust_id = urllib.parse.parse_qs(parts.query).get("illust_id")
            if illust_id and re.fullmatch(r"\d{1,20}", illust_id[0]):
                provider, ident = "pixiv", illust_id[0]

    if not ident:
        return None
    if provider == "bluesky":
        actor, rkey = ident.split("/")
        if not actor.startswith("did:"):
            actor = actor.lower()  # handles are case insensitive
        ident = "%s/%s" % (actor, rkey)
    return SourceRef(provider, "%s:%s" % (provider, ident), url, ident)


_FETCHERS: Dict[str, Callable[[str], ScrapeResult]] = {
    "twitter": _fetch_twitter,
    "bluesky": _fetch_bluesky,
    "pixiv": _fetch_pixiv,
    "patreon": _fetch_patreon,
}

PROVIDERS = tuple(_FETCHERS)


def fetch(provider: str, ident: str) -> ScrapeResult:
    try:
        return _FETCHERS[provider](ident)
    except (KeyError, TypeError, ValueError, AttributeError) as ex:
        raise FetchError("Unexpected response format: %r" % ex) from ex
