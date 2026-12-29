"""Preview-bound, operator-initiated Telegram publishing."""
import hashlib
import json
import os
import re

from urllib.parse import quote, urlsplit

from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity

from . import post_desk, post_images, publication_history
from .bot_language import tr
from .control import transaction
from .editorial_memory import EditorialMemory
from .local import ScoutError


CHANNEL_HANDLE = "@TheMissAI"
CAPTION_LIMIT = 1024
INLINE = re.compile(r"\*\*([^*\n]+)\*\*|`([^`\n]+)`|\|\|([^|\n]+)\|\||(?<!\w)_([^_\n]+)_(?!\w)")
NOTE = re.compile(r"^(?:note|caveat|warning|limitation|important|نکته|هشدار|محدودیت|توجه)(?:[ :：،]|$)", re.I)
HEADING = re.compile(r"^([^:\n]{1,36}:)(?= |\n|$)")
FENCE = re.compile(r"(?m)^```([a-zA-Z0-9_+.-]{0,20})[ ]*\n([\s\S]*?)\n```[ ]*(?=\n|$)")


class FormattedPost(str):
    """Rendered Telegram text with its native entities for the private preview and send."""

    def __new__(cls, text, entities):
        result = super().__new__(cls, text)
        result.entities = entities
        return result


def units(text):
    return len(text.encode("utf-16-le")) // 2


def destination():
    value = os.environ.get("SCOUT_PUBLIC_CHANNEL_ID", "")
    if re.fullmatch(r"-100[0-9]{6,13}", value):
        return int(value)
    return None


def _cc_by_credit(row, field):
    if row["provenance"] != "authorized_feed":
        return ""
    try:
        info = json.loads(row["attribution"])
    except (TypeError, ValueError, KeyError):
        return ""
    if info.get("license") != "https://creativecommons.org/licenses/by/4.0/":
        return ""
    credit = post_desk.attribution(row)
    return (("برگرفته از " if field.endswith("fa") else "Adapted from ") + credit) if credit else ""


def channel_buttons(url, locale, title="", *, include_source=True):
    # Telegram hides native discussion-group comments on any channel post that carries
    # an InlineKeyboardMarkup reply_markup. Keep reply_markup empty so comments stay enabled;
    # source links are rendered cleanly inline via with_source_link().
    return None


def with_source_link(text, url, locale):
    """Insert clean clickable text_link source line(s) above ↳ @TheMissAI without reply_markup."""
    if not url:
        return text
    if isinstance(url, (list, tuple)):
        urls = [u.strip() for u in url if isinstance(u, str) and u.strip()]
    else:
        urls = [u.strip() for u in str(url).splitlines() if u.strip()]
    if not urls:
        return text
    sig = f"↳ {CHANNEL_HANDLE}"
    entries = []
    if len(urls) == 1:
        label = "لینک ابزار / منبع" if locale == "fa" else "Open tool / source"
        entries.append((label, urls[0]))
    else:
        digits = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
        for idx, u in enumerate(urls[:4], 1):
            host = (urlsplit(u).hostname or "").removeprefix("www.")
            num = str(idx).translate(digits) if locale == "fa" else str(idx)
            label = (f"لینک {num} ({host})" if host else f"لینک {num}") if locale == "fa" else (f"Link {num} ({host})" if host else f"Link {num}")
            entries.append((label, u))
    block = "".join(f"🔗 {label}\n" for label, _ in entries)
    entities = list(formatting(text))
    raw = str(text)
    if raw.endswith(sig):
        prefix = raw[:-len(sig)]
        insert_at = units(prefix)
        delta = units(block)
        shifted = [
            ent.model_copy(update={"offset": ent.offset + delta}) if ent.offset >= insert_at else ent
            for ent in entities
        ]
        cursor = insert_at
        for label, u in entries:
            shifted.append(MessageEntity(type="text_link", offset=cursor + units("🔗 "),
                                         length=units(label), url=u))
            cursor += units(f"🔗 {label}\n")
        shifted.sort(key=lambda e: e.offset)
        return FormattedPost(prefix + block + sig, shifted)
    extra = "\n\n" + block.rstrip("\n")
    cursor = units(raw) + units("\n\n")
    for label, u in entries:
        entities.append(MessageEntity(type="text_link", offset=cursor + units("🔗 "),
                                      length=units(label), url=u))
        cursor += units(f"🔗 {label}\n")
    return FormattedPost(raw + extra, entities)


def ready_image(db, actor, job):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='bot_post_images'").fetchone():
        return None
    try:
        state, token = post_images.view(db, actor, job)
        if state != "ready":
            return None
        data = post_images.image(db, actor, job, token)
        suffix = post_images.image_suffix(data)
        return (data, suffix) if suffix else None
    except ScoutError:
        return None


def draft(row, url, field):
    text = json.loads(row["result"])[field].strip()
    if not field.startswith("telegram_"):
        credit = post_desk.attribution(row)
        if credit:
            credit = ("برگرفته از " if field.endswith("fa") else "Adapted from ") + credit
        return "\n\n".join(filter(None, (text, url, credit)))
    # The signature (and legally required CC BY 4.0 credit, when applicable) is rendered
    # outside the authored body; official source links go into clean Telegram inline buttons.
    text = re.sub(r"(?im)(?:\n[ \t]*)+(?:↳[ \t]*)?@TheMissAI[ \t]*$", "", text).rstrip()
    body = render(text)
    credit = _cc_by_credit(row, field)
    footer = "\n\n".join(filter(None, (credit, f"↳ {CHANNEL_HANDLE}")))
    full = body + "\n\n" + footer
    entities = [*body.entities, MessageEntity(type="text_link", offset=units(full)-units(CHANNEL_HANDLE),
                                             length=units(CHANNEL_HANDLE), url="https://t.me/TheMissAI")]
    return FormattedPost(full, entities)


def render(text):
    """Render a small, non-nesting format into literal text and Telegram entities."""
    parts, entities = [], []
    offset = 0
    first = True

    def emit(value, kind=None, **options):
        nonlocal offset
        if not value:
            return
        length = units(value)
        if kind:
            entities.append(MessageEntity(type=kind, offset=offset, length=length, **options))
        parts.append(value)
        offset += length

    def inline(value, heading=False):
        end = 0
        for match in INLINE.finditer(value):
            emit(value[end:match.start()], "bold" if heading else None)
            index = next(i for i, group in enumerate(match.groups()) if group is not None)
            kind = ("bold", "code", "spoiler", "italic")[index]
            emit(match.group(index+1), "bold" if heading and kind == "italic" else kind)
            end = match.end()
        emit(value[end:], "bold" if heading else None)

    def paragraphs(value):
        nonlocal first
        for block in re.split(r"(\n{2,})", value):
            if not block.strip():
                emit(block)
                continue
            # >> lines render as a collapsible expandable_blockquote; > lines as a standard blockquote.
            lines = block.splitlines(keepends=True)
            expandable = all(line.startswith(">> ") for line in lines)
            quoted = (not expandable) and (all(line.startswith("> ") for line in lines) or (
                not first and (block.startswith(("💡","⚠️")) or NOTE.match(block)) and "\n" not in block
                and not INLINE.search(block)))
            if expandable:
                quote_text = "".join(line[3:] for line in lines)
                emit(quote_text, "expandable_blockquote")
            elif quoted:
                quote_text = "".join(line[2:] if line.startswith("> ") else line for line in lines)
                emit(quote_text, "blockquote")
            elif first:
                title, newline, rest = block.partition("\n")
                if title.lstrip('*_') and title.lstrip('*_')[0].isalnum():
                    title = "🔹 " + title
                inline(title, heading=True)
                emit(newline)
                inline(rest)
            else:
                # Style authored bullet lists and short explicit labels; no new steps or facts.
                block = re.sub(r"(?m)^[-•] +", "🔹 ", block)
                heading = HEADING.match(block)
                if heading and not any(mark in heading[1] for mark in ("*", "_", "`")):
                    emit(heading[1], "bold")
                    inline(block[heading.end():])
                else:
                    inline(block)
            first = False

    end = 0
    for match in FENCE.finditer(text):
        paragraphs(text[end:match.start()])
        language, code = match.groups()
        emit(code, "pre", **({"language": language} if language else {}))
        first = False
        end = match.end()
    paragraphs(text[end:])
    return FormattedPost("".join(parts), entities)


def formatting(text):
    if isinstance(text, FormattedPost):
        return text.entities
    # Plain historical strings have no markup to remove.
    title = text.partition("\n")[0]
    return [MessageEntity(type="bold", offset=0, length=units(title))] if title else []


def preview(db, owner, job, locale):
    channel = destination()
    if not channel:
        raise ScoutError(tr("Channel not configured."))
    for row, url in post_desk.ready_reports(db, owner):
        if row["id"] != job or not row["result"] or "Telegram" not in post_desk.targets(row["name"]):
            continue
        field = "telegram_" + locale
        if locale not in ("fa", "en") or not json.loads(row["result"]).get(field):
            break
        if db.execute("SELECT 1 FROM bot_rewrites WHERE job=?", (job,)).fetchone():
            raise ScoutError(tr("Revision pending."))
        text = draft(row, url, field)
        if len(text.encode("utf-16-le")) > 7800:
            break
        style = json.dumps([e.model_dump(exclude_none=True) for e in formatting(text)], sort_keys=True)
        token = hashlib.sha256(f"{channel}/{owner}/{job}/{locale}/{text}/{style}".encode()).hexdigest()[:20]
        return row["input_id"], channel, text, token
    raise ScoutError(tr("Open a fresh preview."))


async def publish(bot, db, owner, job, locale, token, shown, *, authorize=lambda: True,
                  with_image=False, include_source=True):
    publication_history.initialize(db)
    photo = None
    link = None
    with transaction(db):
        if not authorize():
            raise ScoutError(tr("This action requires owner or admin access."))
        key, channel, text, expected = preview(db, owner, job, locale)
        link = next((url for row, url in post_desk.ready_reports(db, owner) if row["id"] == job), None)
        with_link = with_source_link(text, link, locale) if link else text
        if expected != token or shown not in (text, str(with_link)):
            raise ScoutError(tr("Open a fresh preview."))
        outgoing = with_link if include_source and link else text
        if with_image:
            photo = ready_image(db, owner, job)
            if not photo:
                raise ScoutError(tr("Generated image is no longer ready. Open a fresh preview."))
            if units(outgoing) > CAPTION_LIMIT:
                raise ScoutError(tr("Caption exceeds Telegram's 1,024-character photo limit. Shorten the draft or publish text only."))
        if not db.execute("INSERT OR IGNORE INTO channel_posts VALUES (?,?,?,NULL)",
                          (key, channel, token)).rowcount:
            raise ScoutError(tr("Already submitted. Check the channel."))
    # A timeout may follow a successful send. Keep the reservation until reconciled.
    # Never attach reply_markup on channel posts so Telegram's native discussion comments stay active.
    try:
        if with_image and photo:
            img_bytes, suffix = photo
            result = await bot.send_photo(
                channel,
                BufferedInputFile(img_bytes, filename=f"miss-ai-{job}.{suffix}"),
                caption=outgoing,
                caption_entities=formatting(outgoing),
            )
        else:
            result = await bot.send_message(
                channel, outgoing, entities=formatting(outgoing), disable_web_page_preview=True,
            )
    except Exception:
        raise ScoutError(tr("Delivery unconfirmed. Check the channel before retrying.")) from None
    with transaction(db):
        db.execute("UPDATE channel_posts SET message=? WHERE input_id=?", (result.message_id, key))
        publication_history.telegram_confirmed(db, key, owner, job, locale, outgoing)
    try:
        EditorialMemory(db).record_feedback("investigation", job, owner, "approve", "Published to Telegram channel")
    except ScoutError:
        pass
    return f"https://t.me/c/{str(channel)[4:]}/{result.message_id}"


async def check_access(bot):
    channel = destination()
    if not channel:
        return tr("Channel not configured."), False
    try:
        chat = await bot.get_chat(channel)
        if chat.type != "channel" or chat.id != channel:
            return tr("Channel not configured."), False
        member = await bot.get_chat_member(channel, bot.id)
    except Exception:
        return tr("Cannot verify channel access. Check the bot’s Post Messages permission."), False
    name = "@" + chat.username if chat.username else str(channel)
    if member.status == "administrator" and member.can_post_messages:
        return tr("{0} · Ready for operator-approved posts", name), True
    return tr("{0} · Grant Post Messages to the bot.", name), False
