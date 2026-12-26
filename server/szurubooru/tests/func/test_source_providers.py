import io
import json
import urllib.error
from datetime import datetime
from email.message import Message
from unittest.mock import patch

import pytest

from szurubooru import config
from szurubooru.func import source_providers


@pytest.fixture(autouse=True)
def inject_config(config_injector):
    source_providers._paused_until.clear()
    config_injector(
        {
            "user_agent": "test",
            "source_scraping": {
                "user_agent": None,
                "twitter_sources": ["fxtwitter", "vxtwitter", "official"],
            },
        }
    )


def _respond(*payloads):
    return patch(
        "urllib.request.urlopen",
        side_effect=[
            io.BytesIO(json.dumps(payload).encode()) for payload in payloads
        ],
    )


def _http_error(code, headers=None):
    message = Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.HTTPError("", code, "", message, None),
    )


@pytest.mark.parametrize(
    "url,key",
    [
        ("https://twitter.com/jack/status/20", "twitter:20"),
        ("https://x.com/jack/status/20?s=20&t=abc", "twitter:20"),
        ("https://mobile.twitter.com/jack/status/20/photo/1", "twitter:20"),
        ("https://x.com/i/web/status/20", "twitter:20"),
        ("https://fxtwitter.com/jack/status/20", "twitter:20"),
        (
            "https://bsky.app/profile/Name.bsky.social/post/3abc",
            "bluesky:name.bsky.social/3abc",
        ),
        (
            "https://bsky.app/profile/did:plc:ab12/post/3abc",
            "bluesky:did:plc:ab12/3abc",
        ),
        ("https://www.pixiv.net/artworks/123", "pixiv:123"),
        ("https://www.pixiv.net/en/artworks/123#1", "pixiv:123"),
        (
            "https://www.pixiv.net/member_illust.php?illust_id=123",
            "pixiv:123",
        ),
        (
            "https://i.pximg.net/img-original/img/2022/07/26/02/35/50/"
            "123_p0.jpg",
            "pixiv:123",
        ),
        ("https://www.patreon.com/posts/a-title-456", "patreon:456"),
        ("https://patreon.com/posts/456", "patreon:456"),
    ],
)
def test_parse_url(url, key):
    assert source_providers.parse_url(url).key == key


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "http://[invalid",
        "ftp://x.com/jack/status/20",
        "https://x.com/jack",
        "https://notx.com/jack/status/20",
        "https://x.com.example.com/jack/status/20",
        "https://pbs.twimg.com/media/abc.jpg",
        "https://www.pixiv.net/users/123",
        "https://www.patreon.com/somebody",
    ],
)
def test_parse_url_unsupported(url):
    assert source_providers.parse_url(url) is None


def _use_sources(*names):
    config.config["source_scraping"]["twitter_sources"] = list(names)


def test_fetch_twitter():
    _use_sources("official")
    html = (
        '<blockquote><p lang="en" dir="ltr">one &amp; two<br>three '
        '<a href="https://t.co/a">pic.twitter.com/a</a></p>&mdash; someone'
        "</blockquote>"
    )
    with _respond({"html": html}):
        result = source_providers.fetch("twitter", "20")
    assert result == (None, "one & two\nthree", None)


def test_fetch_bluesky_resolves_handle():
    with _respond(
        {"did": "did:plc:ab12"},
        {"posts": [{"record": {"text": "hello\nworld"}}]},
    ) as urlopen:
        result = source_providers.fetch("bluesky", "name.bsky.social/3abc")
    assert result == (None, "hello\nworld", None)
    assert "did%3Aplc%3Aab12" in urlopen.call_args[0][0].full_url


def test_fetch_bluesky_missing_post():
    with _respond({"posts": []}):
        with pytest.raises(source_providers.UnavailableError):
            source_providers.fetch("bluesky", "did:plc:a/3abc")


def test_fetch_pixiv():
    body = {"title": "title", "description": "a<br />b <a href='#'>link</a>"}
    with _respond({"error": False, "body": body}):
        result = source_providers.fetch("pixiv", "123")
    assert result == ("title", "a\nb link", None)


@pytest.mark.parametrize(
    "attributes",
    [
        {"content": "<p>one</p><p>two</p>"},
        {
            "content": None,
            "content_json_string": json.dumps(
                {
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "one"}],
                        },
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "two"}],
                        },
                    ],
                }
            ),
        },
    ],
)
def test_fetch_patreon(attributes):
    attributes = {"title": "title", "current_user_can_view": True} | attributes
    with _respond({"data": {"attributes": attributes}}):
        result = source_providers.fetch("patreon", "456")
    assert result == ("title", "one\ntwo", None)


def test_fetch_patreon_locked_with_title():
    attributes = {"title": "title", "current_user_can_view": False}
    with _respond({"data": {"attributes": attributes}}):
        result = source_providers.fetch("patreon", "456")
    assert result == ("title", None, None)


def test_fetch_patreon_locked_with_nothing_to_show():
    attributes = {"title": "", "current_user_can_view": False}
    with _respond({"data": {"attributes": attributes}}):
        with pytest.raises(source_providers.UnavailableError):
            source_providers.fetch("patreon", "456")


@pytest.mark.parametrize(
    "code,headers,error",
    [
        (404, {}, "UnavailableError"),
        (403, {"Content-Type": "application/json"}, "UnavailableError"),
        (403, {"Content-Type": "text/html"}, "RateLimitedError"),
        (429, {}, "RateLimitedError"),
        (500, {}, "FetchError"),
    ],
)
def test_fetch_http_errors(code, headers, error):
    with _http_error(code, headers):
        with pytest.raises(getattr(source_providers, error)):
            source_providers.fetch("pixiv", "123")


def test_fetch_honors_retry_after():
    with _http_error(429, {"Retry-After": "7200"}):
        with pytest.raises(source_providers.RateLimitedError) as ex:
            source_providers.fetch("pixiv", "123")
    assert ex.value.retry_after == 7200


def test_fetch_unexpected_format():
    with _respond({}):
        with pytest.raises(source_providers.FetchError):
            source_providers.fetch("patreon", "456")


@pytest.mark.parametrize(
    "ident,date,expected",
    [
        # from the ID, which is exact
        (
            "1732824684683784516",
            "December 7, 2023",
            datetime(2023, 12, 7, 18, 9, 33),
        ),
        # too old for that, so from the embed
        ("20", "March 21, 2006", datetime(2006, 3, 21)),
        ("20", "no date", None),
    ],
)
def test_fetch_twitter_published_time(ident, date, expected):
    _use_sources("official")
    html = "<blockquote><p>x</p> <a href='#'>%s</a></blockquote>" % date
    with _respond({"html": html}):
        result = source_providers.fetch("twitter", ident)
    published = result.published_time
    assert (published and published.replace(microsecond=0)) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("2022-07-25T17:35:00+00:00", datetime(2022, 7, 25, 17, 35)),
        ("2022-07-26T02:35:00+09:00", datetime(2022, 7, 25, 17, 35)),
        ("2022-07-25T17:35:00.000Z", datetime(2022, 7, 25, 17, 35)),
        ("yesterday", None),
        (None, None),
    ],
)
def test_fetch_published_time(text, expected):
    body = {"title": "t", "description": "", "createDate": text}
    with _respond({"error": False, "body": body}):
        result = source_providers.fetch("pixiv", "123")
    assert result.published_time == expected


def _responses(*items):
    """Each item is an HTTP error code, a raw body or a JSON payload."""
    effects = []
    for item in items:
        if isinstance(item, int):
            message = Message()
            message["Content-Type"] = "application/json"
            item = urllib.error.HTTPError("", item, "", message, None)
        elif isinstance(item, bytes):
            item = io.BytesIO(item)
        else:
            item = io.BytesIO(json.dumps(item).encode())
        effects.append(item)
    return patch("urllib.request.urlopen", side_effect=effects)


def _hosts(urlopen):
    return [call[0][0].host for call in urlopen.call_args_list]


FX = "api.fxtwitter.com"
VX = "api.vxtwitter.com"
OFFICIAL = "publish.x.com"


def test_fetch_tweet_from_first_source():
    payload = {"tweet": {"text": "full text"}}
    with _responses(payload) as urlopen:
        result = source_providers.fetch("twitter", "1732824684683784516")
    assert result.description == "full text"
    assert result.published_time.year == 2023
    assert _hosts(urlopen) == [FX]


def test_fetch_tweet_from_second_source():
    payload = {"text": "text", "date_epoch": 1142974214}
    with _responses(404, payload) as urlopen:
        result = source_providers.fetch("twitter", "20")
    assert result == (None, "text", datetime(2006, 3, 21, 20, 50, 14))
    assert _hosts(urlopen) == [FX, VX]


def test_fetch_tweet_from_official_source():
    html = "<blockquote><p>text</p></blockquote>"
    with _responses(500, 500, {"html": html}) as urlopen:
        assert source_providers.fetch("twitter", "20").description == "text"
    assert _hosts(urlopen) == [FX, VX, OFFICIAL]


@pytest.mark.parametrize(
    "responses,error",
    [
        # deleted: twitter itself has the last word
        ((404, b"<html>", 404), "UnavailableError"),
        # refused by twitter, and not found by the mirrors right now
        ((404, b"<html>", 403), "MaybeUnavailableError"),
        ((401, 401, 403), "UnavailableError"),
        ((500, 500, 500), "FetchError"),
        ((429, 429, 429), "RateLimitedError"),
    ],
)
def test_fetch_tweet_errors(responses, error):
    with _responses(*responses):
        with pytest.raises(getattr(source_providers, error)) as ex:
            source_providers.fetch("twitter", "20")
    assert type(ex.value).__name__ == error


def test_throttling_source_is_skipped_for_a_while():
    payload = {"text": "text"}
    with _responses(429, payload, payload) as urlopen:
        source_providers.fetch("twitter", "20")
        source_providers.fetch("twitter", "21")
    assert _hosts(urlopen) == [FX, VX, VX]


def test_unused_sources_are_not_asked():
    _use_sources("official")
    with _responses(403) as urlopen:
        with pytest.raises(source_providers.UnavailableError):
            source_providers.fetch("twitter", "20")
    assert _hosts(urlopen) == [OFFICIAL]
