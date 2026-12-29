import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon import Button, types, utils
from telethon.extensions.html import parse

from scout.telegram import ConnectionLost

from proxy_relay.__main__ import poll
from proxy_relay.links import proxy_link, strip_source_references
from proxy_relay.relay import Attachment, Config, Message, State, choose_editorial, choose_proxies, looks_promotional
from proxy_relay.telegram import RelayTelegram, SendDeferred, copied_links, format_posts, public_usernames


NOW = int(time.time()) - 10
CONFIG = Config((1,), (2,), 3)
PROXY = "https://t.me/proxy?server=proxy.example&port=443&secret=" + "42" * 16


def message(channel, identifier, body, *, age=0, username=None, reactions=(), urls=(), footer_urls=()):
    return Message(channel, identifier, datetime.fromtimestamp(NOW - age, UTC), body,
                   urls, username, footer_urls, reactions)


def video_document(*, round_message=False):
    attributes = [types.DocumentAttributeVideo(5, 640, 480, round_message=round_message, supports_streaming=True)]
    return types.Document(234, 345, b"synthetic", datetime.fromtimestamp(NOW, UTC), "video/mp4", 100, 1, attributes)


class SelectionTests(unittest.TestCase):
    def test_proxy_normalization_and_strict_hosts(self):
        alternative = "tg://proxy?secret=" + "42" * 16 + "&port=00443&server=PROXY.Example."
        self.assertEqual(proxy_link(alternative), PROXY)
        for invalid in (PROXY.replace("t.me", "t.me.evil.example"), PROXY + "&port=4",
                        PROXY.replace("proxy.example", "proxy.example/path"),
                        PROXY.replace("t.me", "example.test@t.me")):
            self.assertIsNone(proxy_link(invalid))

    def test_only_clean_proxy_posts_create_a_batch(self):
        clean = message(1, 1, PROXY + "\n@ExampleProxy", username="ExampleProxy")
        unsolicited = message(1, 2, PROXY + "\n\n@another_channel")
        hidden_ad = message(1, 3, PROXY, footer_urls=("https://shop.example/sale",))
        paid = message(1, 4, PROXY + "\nخرید اشتراک")
        stale = message(1, 5, PROXY, age=13 * 3600)
        for rejected in (unsolicited, hidden_ad, paid, stale):
            self.assertEqual(list(choose_proxies(CONFIG, [rejected], set(), NOW)), [])
        duplicate = message(1, 6, PROXY)
        batches = list(choose_proxies(CONFIG, [clean, duplicate], set(), NOW))
        self.assertEqual([[item.origin.message_id for item in batch] for batch in batches], [[1], [6]])
        self.assertEqual(list(choose_proxies(CONFIG, [clean], {(1, 1)}, NOW)), [])

    def test_each_source_post_keeps_all_distinct_proxy_links(self):
        urls = [PROXY.replace("proxy.example", f"proxy{index}.example") for index in range(7)]
        first = message(1, 1, "\n".join(urls + [urls[0]]))
        second = message(1, 2, "\n".join(urls[2:]))
        batches = list(choose_proxies(CONFIG, [first, second], set(), NOW))
        self.assertEqual([[item.url for item in batch] for batch in batches], [urls, urls[2:]])

    def test_editorial_ranking_without_x_links_and_text_deduplication(self):
        liked = message(2, 1, "A highly rated Telegram share", age=60, reactions=(("❤️", 5),))
        fresh = message(2, 2, "A newer Telegram share", age=30, reactions=(("👍", 2), ("😂", 2)))
        ad = message(2, 3, "An ad\nhttps://shop.example/ad", reactions=(("🔥", 100),))
        downvoted = message(2, 4, "Unpopular share", reactions=(("👎", 3), ("👍", 1)))
        old = message(2, 5, "Too old", age=3 * 86400, reactions=(("👍", 500),))
        duplicate = message(2, 6, liked.body, reactions=(("👍", 1),))
        inputs = [fresh, liked, ad, old, downvoted, duplicate]
        choices = choose_editorial(CONFIG, inputs, set(), set(), NOW)
        self.assertEqual([item.origin.message_id for item in choices], [1, 2])
        self.assertEqual(choose_editorial(CONFIG, inputs, {("x", choices[0].key)}, set(), NOW), choices[1:])

    def test_photo_album_is_one_editorial_selection_when_photos_enabled(self):
        left = replace(message(2, 7, "", username="samples"),
                       attachment=Attachment("photo", SimpleNamespace(id=11)), group_id=4)
        right = replace(message(2, 8, "", username="samples"),
                        attachment=Attachment("photo", SimpleNamespace(id=12)), group_id=4)
        self.assertEqual(choose_editorial(CONFIG, [left, right], set(), set(), NOW), [])
        config = replace(CONFIG, include_photos=True)
        picked, = choose_editorial(config, [right, left], set(), set(), NOW)
        self.assertEqual([item.file.id for item in picked.attachments], [11, 12])
        self.assertEqual(picked.origin.message_id, 7)
        self.assertEqual(choose_editorial(config, [right, left], set(), {(2, 7)}, NOW), [])

    def test_disabled_or_unsupported_media_is_not_selected_as_caption_only(self):
        channel = types.Channel(2, "Synthetic", types.ChatPhotoEmpty(), datetime.now(UTC), broadcast=True)
        peer = types.PeerChannel(2)
        sizes = [types.PhotoSize("m", 640, 480, 100)]
        photo = types.Photo(123, 456, b"synthetic", datetime.fromtimestamp(NOW, UTC), sizes, 1)
        picture = types.Message(7, peer, date=datetime.fromtimestamp(NOW, UTC), grouped_id=5,
                                message="Album caption", media=types.MessageMediaPhoto(photo=photo))
        video = types.Message(8, peer, date=datetime.fromtimestamp(NOW, UTC), grouped_id=5,
                              media=types.MessageMediaDocument(document=video_document()))
        unsupported = types.Message(9, peer, date=datetime.fromtimestamp(NOW, UTC), message="Video note caption",
                                    media=types.MessageMediaDocument(document=video_document(round_message=True)))
        album = [copied_links(channel, item) for item in (picture, video)]
        photo_only = replace(CONFIG, include_photos=True)
        self.assertEqual(choose_editorial(photo_only, album, set(), set(), NOW), [])
        enabled = replace(photo_only, include_videos=True)
        picked, = choose_editorial(enabled, album, set(), set(), NOW)
        self.assertEqual([item.kind for item in picked.attachments], ["photo", "video"])
        self.assertEqual(choose_editorial(enabled, [copied_links(channel, unsupported)], set(), set(), NOW), [])
        captioned_video = replace(album[1], body="A video caption", group_id=None)
        self.assertEqual(choose_editorial(photo_only, [captioned_video], set(), set(), NOW), [])

    def test_adapter_reads_inline_urls_and_ignores_protected_posts(self):
        channel = types.Channel(1, "Synthetic", types.ChatPhotoEmpty(), datetime.now(UTC), broadcast=True,
                                usernames=[types.Username("sample", active=True),
                                           types.Username("alternate", active=True), types.Username("inactive")])
        self.assertEqual(public_usernames(channel), ("sample", "alternate"))
        row = getattr(types, "KeyboardInlineButtonRow", types.KeyboardButtonRow)
        markup = types.ReplyInlineMarkup([row([Button.url("Connect", PROXY)])])
        raw = types.Message(7, types.PeerChannel(1), date=datetime.fromtimestamp(NOW, UTC),
                            message="Proxy\n@alternate", reply_markup=markup)
        copied = copied_links(channel, raw)
        self.assertIn(PROXY, copied.urls)
        self.assertFalse(looks_promotional(copied))
        raw.noforwards = True
        self.assertIsNone(copied_links(channel, raw))
        batches = list(choose_proxies(CONFIG, [message(1, 1, PROXY, username="sample")], set(), NOW))
        pick, = choose_editorial(CONFIG, [message(2, 2, "An <interesting> share", username="xsource")],
                                  set(), set(), NOW)
        post, = format_posts((item.url for item in batches[0]), pick.body, destination_username="testchannel")
        written, entities = parse(post)
        self.assertTrue(written.startswith("An <interesting> share"))
        self.assertTrue(written.endswith("\n\nProxy 1\n\n@testchannel"))
        self.assertEqual([entity.url for entity in entities], [PROXY, "https://t.me/testchannel"])

    def test_persian_publisher_brackets_are_normalized(self):
        body = "A source caption\n》لودیسم《\n2 < 3"
        post, = format_posts([PROXY], body, destination_username="testchannel")
        text, _ = parse(post)
        self.assertEqual(text, "A source caption\n«لودیسم»\n2 < 3\n\nProxy 1\n\n@testchannel")

    def test_english_publisher_brackets_are_normalized_alongside_persian_quotes(self):
        body = "》Your local Hooman《. «یکی از یاران حلقه🧙‍♂️»"
        post, = format_posts([PROXY], body, destination_username="testchannel")
        text, _ = parse(post)
        self.assertEqual(text, "«Your local Hooman». «یکی از یاران حلقه🧙‍♂️»\n\nProxy 1\n\n@testchannel")

    def test_long_caption_splits_all_proxies_into_linked_posts(self):
        urls = [PROXY.replace("proxy.example", f"proxy{index}.example") for index in range(110)]
        posts = format_posts(urls, "🌏" * 650, destination_username="testchannel", with_media=True)
        self.assertGreater(len(posts), 2)
        found = []
        for index, post in enumerate(posts):
            text, entities = parse(post)
            self.assertTrue(text.endswith("@testchannel"))
            self.assertLessEqual(len(entities), 100)
            self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 1024 if index == 0 else 4096)
            found.extend(entity.url for entity in entities if proxy_link(entity.url))
        self.assertEqual(found, urls)

    def test_strip_source_references_preserves_proxy_and_other_links(self):
        unrelated = "https://t.me/elsewhere/7"
        body = ("An interesting post.\n\n@XSource\n" + unrelated + "\n"
                "https://t.me/s/XSource/2\nhttps://xsource.t.me/3\n"
                "https://t.me/c/123/4\ntg://resolve?domain=xsource\n"
                "tg://privatepost?channel=123&post=5\n-100123\n" + PROXY)
        self.assertEqual(strip_source_references(body, usernames={"XsOuRcE"}, channel_ids={123}),
                         "An interesting post.\n\n" + unrelated + "\n" + PROXY)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_photo_is_sent_as_telegram_reference_with_proxy_caption(self):
        config = replace(CONFIG, include_photos=True)
        photo = types.Photo(123, 456, b"synthetic", datetime.fromtimestamp(NOW, UTC), [], 1)
        share = replace(message(2, 1, "Interesting screenshot\n@xsource", username="xsource"),
                        attachment=Attachment("photo", photo))
        editorial, = choose_editorial(config, [share], set(), set(), NOW)
        proxies, = choose_proxies(config, [message(1, 2, PROXY)], set(), NOW)
        telegram = object.__new__(RelayTelegram)
        destination = SimpleNamespace(username="testchannel", usernames=())
        telegram.entities = {config.destination: destination, 2: SimpleNamespace(username="xsource", usernames=())}
        telegram.client = AsyncMock()

        await telegram.publish(config.destination, proxies, editorial)

        request = telegram.client.send_file.await_args
        self.assertEqual(request.args, (destination, photo))
        self.assertIsInstance(utils.get_input_media(request.args[1]), types.InputMediaPhoto)
        written, entities = parse(request.kwargs["caption"])
        self.assertNotIn("@xsource", written)
        self.assertEqual([entity.url for entity in entities], [PROXY, "https://t.me/testchannel"])
        telegram.client.send_message.assert_not_called()

    async def test_video_uses_a_telegram_file_reference_with_the_full_caption(self):
        config = replace(CONFIG, include_videos=True)
        video = video_document()
        share = replace(message(2, 1, "Video caption"), attachment=Attachment("video", video))
        editorial, = choose_editorial(config, [share], set(), set(), NOW)
        proxies, = choose_proxies(config, [message(1, 2, PROXY)], set(), NOW)
        telegram = object.__new__(RelayTelegram)
        destination = SimpleNamespace(username="testchannel", usernames=())
        telegram.entities = {config.destination: destination}
        telegram.client = AsyncMock()

        await telegram.publish(config.destination, proxies, editorial)

        request = telegram.client.send_file.await_args
        self.assertEqual(request.args, (destination, video))
        self.assertIsInstance(utils.get_input_media(video), types.InputMediaDocument)
        self.assertEqual(parse(request.kwargs["caption"])[0], "Video caption\n\nProxy 1\n\n@testchannel")
        telegram.client.send_message.assert_not_called()

    async def test_preview_restart_and_explicit_flood_wait(self):
        async def recent(sources, **_):
            return [message(1, 1, PROXY)] if sources == CONFIG.proxy_sources else [message(2, 2, "A Telegram share")]

        telegram = AsyncMock()
        telegram.recent.side_effect = recent
        telegram.publish.side_effect = ConnectionLost()
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            database = Path(tmp) / "relay.sqlite3"
            state = State(database)
            with closing(state.db):
                await poll(CONFIG, state, telegram, preview=True)
                telegram.publish.assert_not_called()
                state.activated_since(CONFIG.destination, NOW - 1)
                with self.assertRaises(ConnectionLost):
                    await poll(CONFIG, state, telegram, preview=False)
            state = State(database)
            with closing(state.db):
                await poll(CONFIG, state, telegram, preview=False)
                self.assertEqual(telegram.publish.await_count, 1)
                self.assertEqual(state.counts(CONFIG.destination, NOW), (0, 1))

                config = Config(CONFIG.proxy_sources, CONFIG.x_sources, 4)
                state.activated_since(config.destination, NOW - 1)
                telegram.publish.side_effect = SendDeferred(75)
                await poll(config, state, telegram, preview=False)
                self.assertGreaterEqual(state.wait_until(), NOW + 75)
                self.assertEqual(state.counts(config.destination, NOW), (0, 0))
