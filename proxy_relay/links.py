"""Recognize Telegram proxy deep links and original X post URLs."""

import base64
import binascii
import ipaddress
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit


TELEGRAM_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
X_PATH = re.compile(
    r"/(?:i/web|[a-zA-Z0-9_]{1,15})/status/([1-9][0-9]{0,19})(?:/(?:photo|video)/[1-9][0-9]*)?/?"
)
POSSIBLE_LINK = re.compile(
    r"(?<![\w/@.:-])(?:https?://|tg:(?://)?|(?:t\.me|telegram\.me|telegram\.dog|x\.com|twitter\.com)/)"
    r"[^\s<>\"'\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069]+",
    re.IGNORECASE,
)
TELEGRAM_MENTION = re.compile(r"(?<![\w/@.])@([a-zA-Z0-9_]{4,32})(?![\w])")
LINK_TRAILING_PUNCTUATION = ".,)]}!?،؛。"
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def text_links(body):
    for match in POSSIBLE_LINK.finditer(body):
        yield match.group().rstrip(LINK_TRAILING_PUNCTUATION)


def split_link(url):
    if len(url) > 1536 or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return None
    if ":" not in url.split("/", 1)[0]:
        url = "https://" + url
    try:
        link = urlsplit(url)
    except ValueError:
        return None
    return link


def is_source_channel_link(url, usernames, channel_ids):
    link = split_link(url)
    if link is None:
        return False
    if link.scheme in {"https", "http"}:
        host = link.netloc.lower().removeprefix("www.")
        if host.endswith(".t.me") and host.removesuffix(".t.me") in usernames:
            return True
        if host not in TELEGRAM_HOSTS:
            return False
        path = unquote(link.path).strip("/").lower().split("/")
        if len(path) >= 2 and path[0] == "c":
            return path[1] in channel_ids
        if len(path) >= 2 and path[0] == "s":
            return path[1] in usernames
        return path[0] in usernames
    if link.scheme == "tg":
        try:
            query = dict(parse_qsl(link.query, max_num_fields=16))
        except ValueError:
            return False
        action = link.netloc or link.path
        return ((action == "resolve" and query.get("domain", "").lower() in usernames)
                or (action == "privatepost" and query.get("channel") in channel_ids))
    return False


def strip_source_references(body, *, usernames, channel_ids):
    usernames = {username.lower() for username in usernames}
    channel_ids = {str(channel_id) for channel_id in channel_ids}
    channel_ids |= {f"-100{channel_id}" for channel_id in channel_ids}

    def replace_link(match):
        original = match.group()
        url = original.rstrip(LINK_TRAILING_PUNCTUATION)
        return original[len(url):] if is_source_channel_link(url, usernames, channel_ids) else original

    lines = []
    for line in body.split("\n"):
        cleaned = POSSIBLE_LINK.sub(replace_link, line)
        cleaned = TELEGRAM_MENTION.sub(lambda match: "" if match[1].lower() in usernames else match[0], cleaned)
        token = cleaned.strip(" \t·•|—:.,!؟،؛()[]{}")
        if token.lower() in usernames or token in channel_ids or (cleaned != line and not token):
            continue
        lines.append(cleaned.rstrip() if cleaned != line else line)
    return "\n".join(lines).strip()


def normalize_server(server):
    server = server.lower()
    if server.startswith("[") and server.endswith("]"):
        server = server[1:-1]
    if "%" in server:
        return None
    try:
        return ipaddress.ip_address(server).compressed
    except ValueError:
        server = server.rstrip(".")
        if len(server) <= 253 and all(HOST_LABEL.fullmatch(label) for label in server.split(".")):
            return server
        return None


def normalize_secret(value):
    try:
        if len(value) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", value):
            decoded = bytes.fromhex(value)
        elif re.fullmatch(r"[A-Za-z0-9_+/-]+={0,2}", value):
            decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        else:
            return None
    except (ValueError, binascii.Error):
        return None
    if len(decoded) == 16 or (len(decoded) == 17 and decoded.startswith(b"\xdd")):
        return decoded.hex()
    if 18 <= len(decoded) <= 270 and decoded.startswith(b"\xee"):
        return decoded.hex()
    return None


def proxy_link(url):
    link = split_link(url)
    if link is None:
        return None
    if link.scheme == "tg" and not (link.netloc and link.path):
        kind = link.netloc or link.path
    elif link.scheme in {"http", "https"} and link.netloc.lower() in TELEGRAM_HOSTS:
        kind = link.path.removeprefix("/")
    else:
        return None
    if kind not in {"proxy", "socks"}:
        return None
    try:
        pairs = parse_qsl(link.query.replace("+", "%2B") if kind == "proxy" else link.query,
                          keep_blank_values=True, strict_parsing=True, max_num_fields=8, errors="strict")
    except ValueError:
        return None
    params = dict(pairs)
    if len(params) != len(pairs):
        return None
    server = normalize_server(params.get("server", ""))
    port = params.get("port", "")
    if server is None or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        return None
    canonical = {"server": server, "port": str(int(port))}
    if kind == "proxy":
        secret = normalize_secret(params.get("secret", ""))
        if secret is None:
            return None
        canonical["secret"] = secret
    else:
        for key in ("user", "pass"):
            value = params.get(key, "")
            if len(value.encode("utf-8")) > 255 or any(ord(char) < 32 or ord(char) == 127 for char in value):
                return None
            if value:
                canonical[key] = value
    result = f"https://t.me/{kind}?{urlencode(canonical)}"
    return result if len(result) <= 1536 else None


def is_x_post_link(url):
    link = split_link(url)
    if link is None or link.scheme not in {"http", "https"} or link.netloc.lower() not in X_HOSTS:
        return False
    return X_PATH.fullmatch(link.path) is not None
