"""Bounded retrieval of explicitly allowlisted public documents."""

from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from dataclasses import dataclass
from datetime import date
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlsplit

from .local import ScoutError

DEFAULT_ALLOWED_HOSTS = frozenset({
    "docs.github.com", "github.com", "api.github.com", "raw.githubusercontent.com", "github.blog", "blog.github.com",
    "docs.python.org", "www.python.org", "www.gnu.org", "opensource.org",
    "openai.com", "developers.openai.com", "learn.chatgpt.com",
    "huggingface.co", "anthropic.com", "www.anthropic.com", "docs.anthropic.com", "claude.ai",
    "blog.google", "ai.google.dev", "deepmind.google", "ai.studio", "aistudio.google.com", "antigravity.google",
    "deepseek.com", "www.deepseek.com", "api-docs.deepseek.com", "platform.deepseek.com",
    "kimi.ai", "www.kimi.com", "platform.kimi.ai", "platform.moonshot.ai",
    "qwen.ai", "qwenlm.github.io", "modelscope.cn", "modelscope.ai",
    "z.ai", "workbuddy.ai", "unsloth.ai", "platform.liquidinteractive.ai",
    "mistral.ai", "docs.mistral.ai",
    "x.ai", "docs.x.ai",
    "groq.com", "console.groq.com", "openrouter.ai", "ollama.com", "lmstudio.ai",
    "replicate.com", "together.ai", "fireworks.ai", "perplexity.ai", "docs.perplexity.ai",
    "cognition.ai", "devin.ai", "cursor.com", "docs.cursor.com",
    "aifree.dev", "arxiv.org", "simonwillison.net", "replit.com",
    "cloudflare.com", "developers.cloudflare.com", "blog.cloudflare.com", "vercel.com", "supabase.com",
    "comfy.org", "blog.comfy.org", "fal.ai", "blog.fal.ai", "runwayml.com", "klingai.com", "pika.art", "krea.ai", "requesty.ai",
    "elevenlabs.io", "suno.com", "udio.com", "higgsfield.ai",
    "venice.ai", "perchance.org", "notrack.ai",
    "www.testingcatalog.com", "testingcatalog.com", "the-decoder.com", "techcrunch.com",
    "openhands.dev", "www.openhands.dev", "aws.amazon.com", "research.nvidia.com",
    "www.iplaysoft.com", "www.ahhhhfs.com",
    "one.google.com", "chatgpt.com", "prompts.chat", "opencode.ai", "app.devin.ai", "koda.flova.ai",
    "loremotion.com", "www.loremotion.com", "hailuoai.video", "minimax.io", "www.minimax.io",
    "hedra.com", "www.hedra.com", "ideogram.ai", "recraft.ai", "lumalabs.ai", "labs.google",
    "notebooklm.google.com", "gemini.google.com", "lmarena.ai", "chat.z.ai", "chat.qwen.ai",
    "chat.deepseek.com", "grok.com", "meta.ai", "lovable.dev", "bolt.new", "v0.dev", "windsurf.com",
    "cerebras.ai", "sambanova.ai", "clipdrop.co", "gamma.app", "napkin.ai", "heygen.com", "www.heygen.com",
    "synthesia.io", "captions.ai", "descript.com", "manus.im", "genspark.ai", "poe.com", "you.com", "phind.com",
})
MAX_URL_LENGTH = 4096


class FetchError(ScoutError):
    """Safe retrieval failure; `code` is suitable for status reporting."""

    def __init__(self, code: str, retry_at: float | None = None):
        self.code = code
        self.retry_at = retry_at
        super().__init__(f"Public document retrieval failed ({code}).")


@dataclass(frozen=True)
class Document:
    url: str
    title: str
    text: str
    published_at: str | None = None


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.skip = 0
        self.in_title = False
        self.published_at = None

    def handle_starttag(self, tag, attrs):
        if tag in {"meta", "time"} and not self.skip and self.published_at is None:
            fields = dict(attrs)
            if fields.get("property") == "article:published_time" or fields.get("itemprop") == "datePublished":
                value = fields.get("content") or fields.get("datetime") or ""
                try:
                    self.published_at = date.fromisoformat(value[:10]).isoformat()
                except ValueError:
                    pass
        if tag in {"script", "style", "noscript", "svg", "template", "nav"}:
            self.skip += 1
        elif tag == "title" and self.skip == 0:
            self.in_title = True
        elif tag in {"br", "p", "div", "li", "tr", "h1", "h2", "h3"} and self.skip == 0:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "svg", "template", "nav"} and self.skip:
            self.skip -= 1
        elif tag == "title":
            self.in_title = False
        elif tag in {"p", "div", "li", "tr", "h1", "h2", "h3"} and self.skip == 0:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skip:
            return
        if self.in_title:
            self.title_parts.append(data)
        self.parts.append(data)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _clean_html(text: str) -> str:
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _json_text(value) -> str:
    found: list[str] = []
    def walk(item):
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, list):
            for part in item:
                walk(part)
        elif isinstance(item, dict):
            for key, part in item.items():
                if key.lower() in {"title", "text", "content", "description", "summary", "body"}:
                    walk(part)
                elif isinstance(part, (dict, list)):
                    walk(part)
    walk(value)
    return _clean(" ".join(found))


def _github_repository_text(value: dict) -> tuple[str, str]:
    """Format only server-owned GitHub repository metadata fields."""
    fields: list[tuple[str, object]] = []
    for key, label in (("full_name", "Full name"), ("fork", "Fork"),
                       ("html_url", "Official URL"), ("homepage", "Homepage")):
        item = value.get(key)
        if isinstance(item, bool) or isinstance(item, str) and item:
            fields.append((label, item))
    license_value = value.get("license")
    if isinstance(license_value, dict):
        spdx = license_value.get("spdx_id")
        if isinstance(spdx, str) and spdx and spdx != "NOASSERTION":
            fields.append(("License SPDX", spdx))
    title = str(value.get("full_name", "")) if isinstance(value.get("full_name"), str) else ""
    return title, "\n".join(f"{label}: {item}" for label, item in fields)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, hostname: str, address: str, timeout: float, context: ssl.SSLContext):
        super().__init__(hostname, 443, timeout=timeout, context=context)
        self._address = address

    def connect(self):
        raw = socket.create_connection((self._address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


class PublicFetcher:
    """HTTPS fetcher which revalidates and pins every destination address."""

    def __init__(self, allowed_hosts=None, *, timeout: float = 10.0,
                 max_bytes: int = 1_000_000, max_redirects: int = 3,
                 resolver=None):
        hosts = DEFAULT_ALLOWED_HOSTS if allowed_hosts is None else allowed_hosts
        try:
            self.allowed_hosts = frozenset(self._host(h) for h in hosts)
        except (ValueError, AttributeError):
            raise ValueError("allowed_hosts must contain valid DNS hostnames") from None
        if not self.allowed_hosts:
            raise ValueError("allowed_hosts cannot be empty")
        if timeout <= 0 or max_bytes < 1 or max_redirects < 0:
            raise ValueError("invalid fetch bounds")
        self.timeout, self.max_bytes, self.max_redirects = timeout, max_bytes, max_redirects
        self._resolver = resolver or socket.getaddrinfo

    @staticmethod
    def _host(host: str) -> str:
        if not isinstance(host, str) or not host or host.endswith("."):
            raise ValueError("invalid host")
        result = host.encode("idna").decode("ascii").lower()
        if len(result) > 253 or any(not label or len(label) > 63 for label in result.split(".")):
            raise ValueError("invalid host")
        if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in result.split(".")):
            raise ValueError("invalid host")
        return result

    def _validate_url(self, url: str) -> tuple[str, str]:
        if (not isinstance(url, str) or len(url) > MAX_URL_LENGTH or "#" in url
                or "?" in url or "\\" in url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url)
                or re.search(r"%(?:3f|5c|0[0-9a-f]|1[0-9a-f]|7f)", url, re.I)):
            raise FetchError("invalid_url")
        try:
            parts = urlsplit(url)
            host = self._host(parts.hostname or "")
            port = parts.port
        except (ValueError, UnicodeError):
            raise FetchError("invalid_url") from None
        if parts.scheme.lower() != "https" or "@" in parts.netloc or parts.username is not None or parts.password is not None or port not in (None, 443):
            raise FetchError("invalid_url")
        if host not in self.allowed_hosts:
            raise FetchError("host_not_allowed")
        return host, parts.path or "/"

    def _addresses(self, host: str) -> list[str]:
        try:
            records = self._resolver(host, 443, type=socket.SOCK_STREAM)
            ips = list(dict.fromkeys(record[4][0] for record in records))
            if not ips or any(not self._is_public_ip(addr) for addr in ips):
                raise FetchError("unsafe_address")
            return ips
        except FetchError:
            raise
        except Exception:
            raise FetchError("fetch_failed") from None

    @staticmethod
    def _is_public_ip(value: str) -> bool:
        try:
            ip = ipaddress.ip_address(value)
            if ip.is_multicast or ip.is_reserved or (isinstance(ip, ipaddress.IPv6Address) and (
                    ip.is_site_local or ip.scope_id or ip.ipv4_mapped or ip in ipaddress.ip_network("2002::/16")
                    or ip in ipaddress.ip_network("2001::/32")
                    or ip in ipaddress.ip_network("64:ff9b::/96")
                    or ip in ipaddress.ip_network("64:ff9b:1::/48"))):
                return False
            return ip.is_global
        except ValueError:
            return False

    def _request(self, host: str, path: str, *, feed_headers=None):
        address = self._addresses(host)[0]
        conn = _PinnedHTTPSConnection(host, address, self.timeout, ssl.create_default_context())
        try:
            headers = {"User-Agent": "ScoutPublicResearch/1.0", "Accept": "text/html, text/plain, application/json",
                       "Accept-Encoding": "identity", "Connection": "close"}
            if feed_headers is not None:
                headers.update(feed_headers)
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            if feed_headers is not None and response.status == 304:
                return {"unchanged": True}
            if response.status in {301, 302, 303, 307, 308}:
                return response.status, response.getheader("Location") or "", b"", response.getheader("Content-Type")
            github_limit = response.status == 403 and host in {"github.com", "api.github.com"} and (
                response.getheader("X-RateLimit-Remaining") == "0" or response.getheader("Retry-After")
            )
            feed_unavailable = feed_headers is not None and response.status == 503 and response.getheader("Retry-After")
            if response.status == 429 or github_limit or feed_unavailable:
                deadlines = []
                retry = response.getheader("Retry-After") or ""
                reset = response.getheader("X-RateLimit-Reset") or ""
                try:
                    if retry.isdecimal() and len(retry) <= 10:
                        deadlines.append(time.time() + int(retry))
                    elif retry:
                        deadlines.append(parsedate_to_datetime(retry).timestamp())
                    if reset.isdecimal() and len(reset) <= 12 and host == "api.github.com":
                        deadlines.append(int(reset))
                except (ValueError, OverflowError, TypeError):
                    pass
                raise FetchError("rate_limited", max(deadlines, default=None))
            if response.status == 404:
                raise FetchError("not_found")
            if response.status < 200 or response.status >= 300:
                raise FetchError("fetch_failed")
            body = response.read(self.max_bytes + 1)
            if len(body) > self.max_bytes:
                raise FetchError("too_large")
            if feed_headers is not None:
                return body, response.getheader("ETag"), response.getheader("Last-Modified"), response.getheader("Content-Type")
            return response.status, "", body, response.getheader("Content-Type")
        except FetchError:
            raise
        except Exception:
            raise FetchError("fetch_failed") from None
        finally:
            conn.close()

    def fetch_feed(self, value, *, max_items=None):
        from dataclasses import asdict

        from .feed_format import MAX_FEED_BYTES, MAX_FEED_ITEMS, parse_feed

        url, etag, modified = value
        host, path = self._validate_url(url)
        headers = {"Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml"}
        for name, value in (("If-None-Match", etag), ("If-Modified-Since", modified)):
            if value and re.fullmatch(r"[ -~]{1,512}", value):
                headers[name] = value
        result = self._request(host, path, feed_headers=headers)
        if isinstance(result, dict):
            return result
        if type(result[0]) is int:
            raise FetchError("redirect_limit")
        body, etag, modified, content_type = result
        media = (content_type or "").split(";", 1)[0].strip().lower()
        if media not in {"application/atom+xml", "application/rss+xml", "application/xml", "text/xml", "application/rdf+xml"}:
            raise FetchError("unsupported_content")
        return {"entries": [asdict(entry) for entry in parse_feed(
            body, url, max_bytes=max(MAX_FEED_BYTES, self.max_bytes),
            max_items=MAX_FEED_ITEMS if max_items is None else max_items)], "etag": etag, "modified": modified}

    def x_short_link(self, url):
        """Read an X short link's destination header without requesting that destination."""
        if not re.fullmatch(r"https://t\.co/[A-Za-z0-9]{1,32}", url):
            raise FetchError("invalid_url")
        host, path = self._validate_url(url)
        status, location, _, _ = self._request(host, path)
        if status not in {301, 302, 303, 307, 308} or not location or len(location) > MAX_URL_LENGTH:
            raise FetchError("invalid_url")
        return location

    async def fetch(self, url: str) -> Document:
        current = url
        for redirect in range(self.max_redirects + 1):
            host, path = self._validate_url(current)
            try:
                status, location, body, content_type = await asyncio.wait_for(
                    asyncio.to_thread(self._request, host, path), timeout=self.timeout
                )
            except asyncio.TimeoutError:
                raise FetchError("fetch_failed") from None
            if status in {301, 302, 303, 307, 308}:
                if redirect >= self.max_redirects or not location:
                    raise FetchError("redirect_limit")
                current = urljoin(current, location)
                continue
            media = (content_type or "").split(";", 1)[0].strip().lower()
            try:
                decoded = body.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise FetchError("unsupported_content") from None
            published_at = None
            if media in {"text/html", "application/xhtml+xml"}:
                parser = _TextParser()
                parser.feed(decoded)
                title, text = _clean(" ".join(parser.title_parts)), _clean_html("".join(parser.parts))
                published_at = parser.published_at
            elif media == "text/plain":
                title, text = "", _clean_html(decoded)
            elif media == "application/json" or media.endswith("+json"):
                try:
                    value = json.loads(decoded)
                except (ValueError, RecursionError):
                    raise FetchError("unsupported_content") from None
                is_github_repo = host == "api.github.com" and path.startswith("/repos/") and isinstance(value, dict)
                if is_github_repo:
                    title, text = _github_repository_text(value)
                else:
                    title = _clean(str(value.get("title", ""))) if isinstance(value, dict) else ""
                    text = _json_text(value)
            else:
                raise FetchError("unsupported_content")
            return Document(current, title, text, published_at)
        raise FetchError("redirect_limit")

    async def search_github(self, terms: str) -> list[str]:
        """Use only the fixed repository search route, with bounded keyword input."""
        host = "api.github.com"
        if host not in self.allowed_hosts or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}", terms):
            raise FetchError("invalid_url")
        path = "/search/repositories?" + urlencode({"q": terms + " in:name", "per_page": 3})
        status, _, body, media = await asyncio.to_thread(self._request, host, path)
        if status != 200 or (media or "").split(";", 1)[0].strip() != "application/json":
            raise FetchError("unsupported_content")
        try:
            items = json.loads(body)["items"]
            if not isinstance(items, list):
                raise ValueError
            names = (item.get("full_name") for item in items[:3] if isinstance(item, dict))
            return [f"https://api.github.com/repos/{name}" for name in names
                    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", name)]
        except (KeyError, TypeError, ValueError, RecursionError):
            raise FetchError("unsupported_content") from None
