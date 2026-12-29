"""Superpowers Social individual timelines and collector-only credentials."""

import http.client
import json
import os
import re
import ssl
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from .x_quota import _valid_reference

MAX_BODY = 512 * 1024
POST_ID = re.compile(r"[1-9][0-9]{0,19}")


class ProviderFailure(Exception):
    def __init__(self, kind, delay=0):
        super().__init__(kind)
        self.kind = kind
        self.delay = delay


@dataclass(frozen=True)
class TimelinePost:
    id: str
    created_at: int
    text: str


@dataclass(frozen=True)
class TimelinePage:
    posts: tuple[TimelinePost, ...]
    cursor: str | None
    author_id: str | None = None


def credential(directory, label, name):
    if not (_valid_reference(label) and _valid_reference(name)):
        return None
    path = directory / label / name
    systemd_directory = os.environ.get("CREDENTIALS_DIRECTORY")
    systemd = systemd_directory and Path(systemd_directory) == directory
    if systemd:
        path = directory / f"x.{label}.{name}"
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            restricted_bits = 0o037 if systemd else 0o077
            if not stat.S_ISREG(mode) or (os.name != "nt" and mode & restricted_bits):
                return None
            value = stream.read(513).strip()
    except OSError:
        return None
    if len(value) <= 512 and re.fullmatch(rb"[A-Za-z0-9_.~+/=-]+", value):
        return value.decode("ascii")
    return None


def _json(raw):
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise ProviderFailure("invalid_response") from None


def _timeline_text(raw):
    """Decode the timeline object and allow the gateway's trailing stats line."""
    raw = raw.lstrip()
    try:
        payload, end = json.JSONDecoder().raw_decode(raw)
    except (ValueError, RecursionError):
        raise ProviderFailure("invalid_response") from None
    suffix = raw[end:].strip()
    if suffix and (not raw[end:].startswith(("\n", "\r\n")) or len(suffix) > 256
                   or len(suffix.splitlines()) != 1 or not re.search(r"\bstats\b", suffix, re.IGNORECASE)):
        raise ProviderFailure("invalid_response")
    return payload


def _rpc_result(body, content_type, request_id):
    if content_type == "application/json":
        messages = [_json(body)]
    elif content_type == "text/event-stream":
        messages = []
        for event in body.replace(b"\r\n", b"\n").split(b"\n\n"):
            data = [line[5:].lstrip(b" ") for line in event.split(b"\n") if line.startswith(b"data:")]
            if data:
                messages.append(_json(b"\n".join(data)))
    else:
        raise ProviderFailure("invalid_response")
    for message in messages:
        if isinstance(message, dict) and message.get("id") == request_id:
            result = message.get("result")
            if isinstance(result, dict) and not result.get("isError"):
                return result
            raise ProviderFailure("tool_error")
    raise ProviderFailure("invalid_response")


def _retry_after(value):
    if value and value.isascii() and value.isdigit() and len(value) <= 9:
        return int(value)
    if value:
        try:
            return max(0, int((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            pass
    return 0


class SuperpowersTimeline:
    def timeline(self, key, handle, cursor, count):
        if not re.fullmatch(r"[a-z0-9_]{1,15}", handle) or not 1 <= count <= 20:
            raise ProviderFailure("invalid_request")
        arguments = {"handle": handle, "count": count}
        if cursor is not None:
            arguments["cursor"] = cursor
        return parse_page(self.tool(key, "twitter-user-tweets", arguments), handle, count)

    def tool(self, key, name, arguments):
        headers = {
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-11-25",
        }
        protocol = "2025-11-25"
        initialized, session = self._post(headers, "initialize", {
            "protocolVersion": protocol, "capabilities": {},
            "clientInfo": {"name": "scout-x", "version": "1"},
        }, 1)
        if initialized.get("protocolVersion") != protocol:
            raise ProviderFailure("protocol_version")
        if session is not None:
            if not re.fullmatch(r"[!-~]{1,256}", session):
                raise ProviderFailure("invalid_response")
            headers["Mcp-Session-Id"] = session
        self._post(headers, "notifications/initialized", {}, None)
        result, _ = self._post(headers, "tools/call", {"name": name, "arguments": arguments}, 2)
        return result

    def _post(self, headers, method, params, request_id):
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            request["id"] = request_id
        connection = http.client.HTTPSConnection("superpowers.social", timeout=12, context=ssl.create_default_context())
        try:
            connection.request("POST", "/mcp", json.dumps(request), headers)
            with connection.getresponse() as response:
                if response.status in (401, 403):
                    raise ProviderFailure("authorization", _retry_after(response.getheader("Retry-After")))
                if response.status in (402, 429):
                    raise ProviderFailure("quota_exhausted" if response.status == 402 else "rate_limited",
                                          _retry_after(response.getheader("Retry-After")))
                if request_id is None and response.status in (200, 202, 204):
                    return {}, None
                if response.status != 200:
                    raise ProviderFailure("http_error", _retry_after(response.getheader("Retry-After")))
                content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                session = response.getheader("Mcp-Session-Id")
                if content_type == "text/event-stream":
                    return self._read_events(response, request_id), session
                body = response.read(MAX_BODY + 1)
                if len(body) > MAX_BODY:
                    raise ProviderFailure("response_too_large")
                return _rpc_result(body, content_type, request_id), session
        except (OSError, http.client.HTTPException, UnicodeError):
            raise ProviderFailure("transport") from None
        finally:
            connection.close()

    @staticmethod
    def _read_events(response, request_id):
        total = 0
        data = []
        while line := response.readline(MAX_BODY + 1):
            total += len(line)
            if total > MAX_BODY:
                raise ProviderFailure("response_too_large")
            if line.startswith(b"data:"):
                data.append(line[5:].strip())
            elif line in (b"\n", b"\r\n") and data:
                message = _json(b"\n".join(data))
                data.clear()
                if isinstance(message, dict) and message.get("id") == request_id:
                    result = message.get("result")
                    if isinstance(result, dict) and not result.get("isError"):
                        return result
                    raise ProviderFailure("tool_error")
        raise ProviderFailure("invalid_response")


def tool_payload(result):
    payload = result.get("structuredContent")
    if payload is None:
        content = result.get("content")
        if not isinstance(content, list) or not content or not isinstance(content[0], dict):
            raise ProviderFailure("invalid_response")
        raw = content[0].get("text")
        if not isinstance(raw, str):
            raise ProviderFailure("invalid_response")
        payload = _timeline_text(raw)
    return payload


def parse_page(result, handle, count):
    payload = tool_payload(result)
    if not isinstance(payload, dict):
        raise ProviderFailure("invalid_response")
    tweets = payload.get("tweets")
    cursor = payload.get("nextCursor", payload.get("next_cursor", payload.get("cursor")))
    if not isinstance(tweets, list) or len(tweets) > count:
        raise ProviderFailure("invalid_response")
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4096):
        raise ProviderFailure("invalid_response")
    if cursor:
        try:
            cursor.encode("utf-8")
        except UnicodeError:
            raise ProviderFailure("invalid_response") from None
    posts = []
    author_id = None
    for tweet in tweets:
        try:
            post, observed_author_id = _parse_post(tweet, handle)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            raise ProviderFailure("invalid_post") from None
        if observed_author_id:
            if author_id and author_id != observed_author_id:
                raise ProviderFailure("source_identity_changed")
            author_id = observed_author_id
        posts.append(post)
    return TimelinePage(tuple(posts), cursor or None, author_id)


def _parse_post(tweet, handle):
    identifier = tweet["id"]
    if type(identifier) is int:
        identifier = str(identifier)
    author = tweet["author"]
    author_id = None
    if isinstance(author, dict):
        author_id = author.get("id")
        if author_id is not None:
            author_id = str(author_id)
            if not POST_ID.fullmatch(author_id):
                raise ValueError
        author = author.get("userName", author.get("username", author.get("screen_name")))
    if not isinstance(author, str) or author.removeprefix("@").lower() != handle:
        raise ValueError
    text = tweet["text"]
    if not isinstance(identifier, str) or not POST_ID.fullmatch(identifier) or not isinstance(text, str) or len(text) > 32_000:
        raise ValueError
    entities = tweet.get("entities")
    url_items = entities.get("urls") if isinstance(entities, dict) else tweet.get("urls")
    if isinstance(url_items, list):
        for entry in url_items[:20]:
            if not isinstance(entry, dict):
                continue
            short = entry.get("url")
            expanded = entry.get("unwound_url") or entry.get("expanded_url") or entry.get("expandedUrl")
            if (isinstance(short, str) and isinstance(expanded, str)
                    and short.startswith("https://t.co/") and expanded.startswith("https://")
                    and len(expanded) <= 1024):
                text = text.replace(short, expanded)
    text = text[:32_000]
    text.encode("utf-8")
    timestamp = tweet["createdAt"]
    try:
        date = datetime.fromisoformat(timestamp)
    except ValueError:
        date = parsedate_to_datetime(timestamp)
    if date.tzinfo is None:
        raise ValueError
    return TimelinePost(identifier, int(date.timestamp()), text), author_id
