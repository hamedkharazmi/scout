"""Validation and language-independent keys for local editorial examples."""

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .local import ScoutError
from .providers import CATEGORIES
from .research import public_url

ACCOUNT = "The_MissAI"
TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
LINK = re.compile(r"https?://[^\s<>\"']+", re.I)
CATEGORY_TERMS = {
    "tool": ("ai tool", "ابزار", "ابزار هوش مصنوعی"),
    "technique": ("technique", "quantization", "rerank", "روش", "تکنیک", "کوانتیزه"),
    "affordable_access": ("free", "affordable", "free tier", "رایگان", "ارزان", "سهمیه"),
    "open_source": ("open source", "open-source", "github", "متن باز", "متن‌باز", "گیت هاب"),
    "workflow": ("workflow", "pipeline", "گردش کار", "فرایند", "خط لوله"),
    "tutorial": ("tutorial", "walkthrough", "step by step", "آموزش", "گام به گام"),
    "discovery": ("discovery", "new tool", "کشف", "یافته"),
    "news": ("announcement", "news", "اخبار", "خبر", "اعلام"),
    "promotion": ("promotion", "sponsored", "advertisement", "تبلیغ", "تبلیغات", "اسپانسر"),
    "other": ("other", "سایر"),
}
STOP_WORDS = set("the with from that this for and more into your tools tool available use using can their new "
                 "example examples sample samples synthetic fixture fixtures "
                 "این برای است های که یک با از به را در می ابزار جدید برای".split())
WEAK_MEMORY_TERMS = set((
    "about access account accounts adds after again against also and app apps automated based before benefit "
    "build check claims compare concrete cost costs current data demo described details different discover "
    "document documentation draft easy editorial evidence feature features find first free future get guide "
    "how include input item key known latest least link local make material may method model models more "
    "new now offer online only open options output paid plan possible practical project public reader readers "
    "real research requires results review run says score search service setup show small some source sources "
    "specific step steps still support supports test testing text then thing time try useful used value verify "
    "where will work workflow works would website without رایگان استفاده اکانت ثبت نام دسترسی جدید حالا "
    "مدل مصنوعی هوش ساخت خبر قابلیت ابزار هزینه سایت تست آموزش بررسی معرفی امروز استفاده نسخه بیشتر"
).split())

# These aliases corroborate a shared task or constraint across the two editorial languages.
MEMORY_TASKS = {
    "video_generation": ("video generation", "video generator", "generate video", "ai video", "ساخت ویدیو",
                         "ساخت ویدیوی", "ویدیوهای هوش", "تولید ویدیو", "ویدیوی هوش", "ویدیوی AI"),
    "image_generation": ("image generation", "image editing", "visual workflow", "rendering", "ساخت تصویر", "ویرایش عکس", "ساخت عکس"),
    "model_chat": ("chat models", "model chat", "chat privately", "chat locally", "چت", "گفتگو با مدل"),
    "model_access": ("model access", "model api", "inference api", "دسترسی مدل", "مدل‌های هوش", "توکن رایگان", "api رایگان"),
    "audio_cleanup": ("audio cleanup", "noise removal", "remove noise", "denoise audio", "حذف نویز", "حذف نویز صدا"),
    "document_ocr": ("ocr", "optical character recognition", "تبدیل تصویر به متن", "تشخیص متن"),
    "uncensored_ai": ("uncensored", "no filter", "unfiltered", "بدون سانسور", "بدون فیلتر"),
    "free_compute": ("free vps", "free gpu", "free server", "free hosting", "سرور رایگان", "vps رایگان", "هاستینگ رایگان"),
    "free_offer": ("free trial", "free credits", "free pro", "free max", "اشتراک رایگان", "اعتبار رایگان", "آفر رایگان"),
    "prompt_library": ("prompt library", "prompt collection", "مجموعه پرامپت", "کتابخونه پرامپت", "پرامپت آماده"),
    "tutorial": CATEGORY_TERMS["tutorial"],
}
MEMORY_DETAILS = {
    "reference_image": ("reference image", "reference frame", "تصویر مرجع", "عکس مرجع"),
    "character_identity": ("character continuity", "character consistency", "character identity", "recurring character", "حفظ کاراکتر", "حفظ کاراکترها", "ثبات شخصیت"),
    "local_execution": ("offline", "self hosted", "on your own computer", "personal computer", "لوکال", "آفلاین", "کامپیوتر خودت"),
    "watermark": ("no watermark", "without watermark", "without a watermark", "بدون واترمارک"),
    "no_card": ("no credit card", "without credit card", "credit card", "بدون کارت بانکی", "بدون نیاز به کارت"),
    "recurring_quota": ("daily credits", "daily quota", "periodic credits", "رایگان روزانه", "سهمیه روزانه", "شارژ روزانه"),
}
NUMBER = re.compile(r"[1-9][0-9]{0,29}")
ORG_REPO = re.compile(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?")
TRANSLATE = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "ۀ": "ه", "ـ": "",
                           "\u200c": " ", "\u200d": " ", **{x: str(i) for i, x in enumerate("۰۱۲۳۴۵۶۷۸۹")},
                           **{x: str(i) for i, x in enumerate("٠١٢٣٤٥٦٧٨٩")}})


def normalize_text(value):
    normalized = unicodedata.normalize("NFKC", value).casefold().translate(TRANSLATE)
    return " ".join(TOKEN.findall("".join(c for c in normalized if unicodedata.category(c) != "Mn")))


def keywords(text):
    return list(dict.fromkeys(word for word in normalize_text(text).split() if 2 < len(word) <= 40 and word not in STOP_WORDS))


def memory_terms(terms):
    return {term for term in terms if term not in WEAK_MEMORY_TERMS and not term.isdecimal()}


def memory_topics(normalized, aliases):
    return {topic for topic, phrases in aliases.items() if any(
        f" {normalize_text(phrase)} " in normalized for phrase in phrases
    )}


def specific_resources(links):
    resources = set()
    for link in links:
        parts = urlsplit(link)
        path = parts.path.casefold().strip("/")
        if path in {"", "about", "docs", "documentation", "home", "pricing", "products"}:
            continue
        if parts.hostname in {"github.com", "x.com", "twitter.com"} and "/" not in path:
            continue
        resources.add(link)
    return resources


def remove_links(value):
    return LINK.sub(" ", value)


def text_digest(text):
    words = normalize_text(remove_links(text)).split()
    return hashlib.sha256(" ".join(words).encode()).hexdigest() if len(words) >= 4 else ""


def categories_for(text, declared=()):
    exact = {normalize_text(alias): key for key, aliases in CATEGORY_TERMS.items() for alias in (key, *aliases)}
    found = {exact.get(normalize_text(item)) for item in declared}
    haystack = " " + normalize_text(text) + " "
    found.update(key for key, aliases in CATEGORY_TERMS.items()
                 if any(f" {normalize_text(alias)} " in haystack for alias in aliases))
    return [key for key in CATEGORIES if key in found]


def safe_link(value):
    """Canonical comparison key only. Never resolves or fetches a URL."""
    if not valid_string(value, 1024):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
        if (parts.scheme not in ("https", "http") or not parts.hostname or port not in (None, 80, 443)
                or parts.username is not None or parts.password is not None or "@" in parts.netloc):
            return None
        base = urlunsplit(("https", parts.hostname, parts.path.rstrip("/") or "/", "", ""))
        public_url(base)
        query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=32)
                                 if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid")))
        return base + ("?" + query if query else "")
    except (ScoutError, ValueError):
        return None


def list_text(value, max_items=12, max_length=200):
    if not isinstance(value, list) or len(value) > max_items or any(not valid_string(x, max_length) for x in value):
        raise ScoutError("An import list contains invalid text or too many entries.")
    return list(dict.fromkeys(item.strip() for item in value))


def archive_link(value):
    try:
        parts = urlsplit(value)
        return (parts.scheme in ("https", "http") and parts.hostname and "." in parts.hostname
                and "@" not in parts.netloc and all(ord(c) >= 33 and ord(c) != 127 and c != "\\" for c in value))
    except ValueError:
        return False


def valid_string(value, limit, *, blank=False):
    try:
        return isinstance(value, str) and (blank or bool(value.strip())) and len(value.encode()) <= 4 * limit and len(value) <= limit and "\x00" not in value
    except UnicodeError:
        return False


def date_utc(value):
    if not isinstance(value, str) or len(value) > 50:
        raise ScoutError("Use an ISO 8601 date and timezone for each timestamp.")
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is None:
            raise ValueError
        return date.astimezone(UTC).isoformat(timespec="seconds")
    except (ValueError, OverflowError):
        raise ScoutError("Use an ISO 8601 date and timezone for each timestamp.") from None


def post_id(value, *, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not NUMBER.fullmatch(value):
        raise ScoutError("X post and thread IDs must be decimal strings.")
    return value


def read_import(payload):
    if not isinstance(payload, dict) or payload.get("format") != "scout-x-v1":
        raise ScoutError("Use the documented scout-x-v1 JSON format.")
    if str(payload.get("account", "")).lstrip("@").casefold() != ACCOUNT.casefold():
        raise ScoutError("This import is limited to the owner-supplied @The_MissAI archive.")
    posts = payload.get("posts")
    if not isinstance(posts, list) or not 1 <= len(posts) <= 50_000:
        raise ScoutError("Provide an array of 1–50,000 posts.")
    collected = date_utc(payload["collected_at"]) if "collected_at" in payload else None
    seen = set()
    result = []
    for row in posts:
        if not isinstance(row, dict):
            raise ScoutError("Each post must be an object.")
        identifier = post_id(row.get("id"))
        if identifier in seen:
            raise ScoutError("Each X post ID may appear once in an import.")
        seen.add(identifier)
        text = row.get("text")
        if not valid_string(text, 20_000):
            raise ScoutError("Supply the original post text, up to 20,000 characters.")
        url = row.get("url", f"https://x.com/{ACCOUNT}/status/{identifier}")
        if not isinstance(url, str) or not re.fullmatch(
            rf"https://(?:www\.)?(?:x|twitter)\.com/{ACCOUNT}/status/{identifier}/?", url, re.I
        ):
            raise ScoutError("Each original post URL must match the archive account and post ID.")
        links = list_text(row.get("links", []), 40, 1024)
        # Preserve supplied link spelling separately from canonical lookup keys.
        if any(not archive_link(link) for link in links):
            raise ScoutError("Supply HTTP or HTTPS links without embedded credentials.")
        embedded = (link.rstrip(".,)") for link in LINK.findall(text)[:40])
        links = list(dict.fromkeys([*links, *(link for link in embedded if archive_link(link))]))
        metrics = row.get("metrics", {})
        allowed_metrics = {"likes", "replies", "reposts", "quotes", "views", "bookmarks"}
        if not isinstance(metrics, dict) or not set(metrics) <= allowed_metrics or any(
            type(value) is not int or not 0 <= value < 2**63 for value in metrics.values()
        ):
            raise ScoutError("Engagement metrics must be recognized nonnegative integers.")
        captured = date_utc(row["collected_at"]) if "collected_at" in row else collected
        if metrics and captured is None:
            raise ScoutError("Engagement metrics require a collection timestamp.")
        reply = post_id(row.get("reply_to_id"), optional=True)
        if reply == identifier:
            raise ScoutError("A post cannot reply to itself.")
        result.append((identifier, text, url, date_utc(row.get("published_at")),
                       post_id(row.get("conversation_id"), optional=True), reply,
                       links, list_text(row.get("categories", [])), list_text(row.get("benefits", []), 8, 300),
                       list_text(row.get("entities", [])), captured, metrics))
    return result


def feature_data(text, name="", declared=(), entities=(), urls=()):
    links = list(dict.fromkeys(key for url in (*urls, *LINK.findall(text)) if (key := safe_link(url.rstrip(".,)")))))
    entities = list(dict.fromkeys(normalize_text(entity) for entity in entities if normalize_text(entity)))
    for link in links:
        parts = urlsplit(link)
        if parts.hostname == "github.com" and ORG_REPO.fullmatch(parts.path):
            entities.append(normalize_text(parts.path.strip("/").split("/")[-1]))
    clean = remove_links(text)
    return {"terms": keywords(name + " " + clean), "categories": categories_for(name + " " + clean, declared),
            "entities": list(dict.fromkeys(entities)), "links": links, "digest": text_digest(text)}


def candidate_features(text, name="", category=None):
    try:
        data = json.loads(text) if text.lstrip().startswith("{") else None
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict) and isinstance(data.get("summary"), str):
        summary = data["summary"]
        entities = [item for item in data.get("entities", []) if isinstance(item, str)] if isinstance(data.get("entities"), list) else []
        sources = [s.get("url") for s in data.get("sources", []) if isinstance(s, dict) and isinstance(s.get("url"), str)] if isinstance(data.get("sources"), list) else []
        claims = [c["text"] for c in data.get("claims", []) if isinstance(c, dict) and isinstance(c.get("text"), str)] if isinstance(data.get("claims"), list) else []
        name = name or (data["name"] if isinstance(data.get("name"), str) else "")
        text = "\n".join([summary, *claims])
    else:
        entities, sources = [], []
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    return text, feature_data(text, name, [category] if category else (), entities, sources)
