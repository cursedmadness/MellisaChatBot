"""Проверки музыкального модуля: разбор ссылок, метаданные, отдача файла."""
import importlib
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiogram


def load_modules():
    package = ModuleType("routers")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "routers")]
    config = ModuleType("config")
    config.MUSIC_COOLDOWN_SECONDS = 30
    config.MUSIC_MAX_FILE_MB = 49
    config.MUSIC_TEMP_DIR = ""
    config.SPOTIFY_CLIENT_ID = None
    config.SPOTIFY_CLIENT_SECRET = None
    config.YANDEX_MUSIC_TOKEN = None
    with patch.dict(sys.modules, {"routers": package, "config": config}):
        for name in ("routers.music_service", "routers.music"):
            sys.modules.pop(name, None)
        service = importlib.import_module("routers.music_service")
        handler = importlib.import_module("routers.music")
    return service, handler


service_module, music_module = load_modules()


class FakeResponse:
    def __init__(self, status: int, payload: dict):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def text(self):
        return self._payload.get("__html__", "")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    closed = False

    def __init__(self, post_response=None, get_response=None):
        self.post_response = post_response
        self.get_response = get_response
        self.post_kwargs = {}
        self.get_kwargs = {}

    def post(self, url, **kwargs):
        self.post_kwargs = kwargs
        return self.post_response

    def get(self, url, **kwargs):
        self.get_kwargs = kwargs
        return self.get_response


class ParseTests(unittest.TestCase):
    def test_spotify_links(self):
        for text, expected in [
            ("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC", "4uLU6hMCjMI75M1A2tKUQC"),
            ("https://open.spotify.com/intl-ru/track/4uLU6hMCjMI75M1A2tKUQC?si=abc", "4uLU6hMCjMI75M1A2tKUQC"),
            ("spotify:track:4uLU6hMCjMI75M1A2tKUQC", "4uLU6hMCjMI75M1A2tKUQC"),
        ]:
            with self.subTest(text=text):
                ref = service_module.parse_link(text)
                self.assertIsNotNone(ref)
                self.assertEqual(ref.provider, "spotify")
                self.assertEqual(ref.track_id, expected)

    def test_yandex_links(self):
        for text, expected in [
            ("https://music.yandex.ru/album/12345/track/6789", "6789"),
            ("https://music.yandex.com/track/6789", "6789"),
            ("https://music.yandex.ru/album/1/track/6789?from=serp", "6789"),
        ]:
            with self.subTest(text=text):
                ref = service_module.parse_link(text)
                self.assertIsNotNone(ref)
                self.assertEqual(ref.provider, "yandex")
                self.assertEqual(ref.track_id, expected)

    def test_unsupported_links(self):
        for text in [
            "https://open.spotify.com/album/4uLU6hMCjMI75M1A2tKUQC",
            "https://music.apple.com/track/1",
            "https://youtu.be/dQw4w9WgXcQ",
            "просто текст",
            None,
        ]:
            with self.subTest(text=text):
                self.assertIsNone(service_module.parse_link(text))

    def test_extract_link_from_sentence(self):
        text = "песня https://music.yandex.ru/track/6789 послушай"
        self.assertEqual(
            music_module.extract_link(text), "https://music.yandex.ru/track/6789"
        )
        self.assertIsNone(music_module.extract_link("просто болтовня"))


class HelperTests(unittest.TestCase):
    def test_split_display_title(self):
        for raw, title, artists in [
            ("Artist - Song", "Song", "Artist"),
            ("Artist — Song", "Song", "Artist"),
            ("Just Song", "Just Song", ""),
        ]:
            with self.subTest(raw=raw):
                got_title, got_artists = service_module._split_display_title(raw)
                self.assertEqual((got_title, got_artists), (title, artists))

    def test_meta_content_both_orders(self):
        html1 = '<meta property="og:title" content="A - B">'
        self.assertEqual(service_module._meta_content(html1, "og:title"), "A - B")
        html2 = '<meta content="A - B" property="og:title">'
        self.assertEqual(service_module._meta_content(html2, "og:title"), "A - B")
        self.assertIsNone(service_module._meta_content("<html></html>", "og:title"))


class SpotifyTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_track_metadata(self):
        session = FakeSession(
            post_response=FakeResponse(200, {"access_token": "t", "expires_in": 3600}),
            get_response=FakeResponse(
                200,
                {
                    "name": "Song",
                    "artists": [{"name": "A"}, {"name": "B"}],
                    "duration_ms": 200000,
                    "album": {"images": [{"url": "http://cover"}]},
                },
            ),
        )
        client = service_module.SpotifyClient("id", "secret", session=session)
        ref = service_module.TrackRef("spotify", "abc", "url")
        info = await client.fetch_track(ref)
        self.assertEqual(info.title, "Song")
        self.assertEqual(info.artists, "A, B")
        self.assertEqual(info.duration_sec, 200)
        self.assertEqual(info.cover_url, "http://cover")
        self.assertIn("Authorization", session.get_kwargs["headers"])

    async def test_oembed_works_without_credentials(self):
        session = FakeSession(
            get_response=FakeResponse(
                200, {"title": "Artist - Song", "thumbnail_url": "http://cover"}
            )
        )
        client = service_module.SpotifyClient(None, None, session=session)
        info = await client.fetch_track(service_module.TrackRef("spotify", "abc", "url"))
        self.assertEqual(info.title, "Song")
        self.assertEqual(info.artists, "Artist")
        self.assertEqual(info.cover_url, "http://cover")

    async def test_page_metadata_gives_artist(self):
        html = (
            '<meta property="og:title" content="Song">'
            '<meta property="og:description" content="Artist · Album · Song · 1987">'
            '<meta property="og:image" content="http://cover">'
        )
        session = FakeSession(get_response=FakeResponse(200, {"__html__": html}))
        client = service_module.SpotifyClient(None, None, session=session)
        info = await client.fetch_track(service_module.TrackRef("spotify", "abc", "url"))
        self.assertEqual(info.title, "Song")
        self.assertEqual(info.artists, "Artist")
        self.assertEqual(info.cover_url, "http://cover")

    async def test_oembed_failure_is_explained(self):
        session = FakeSession(get_response=FakeResponse(429, {}))
        client = service_module.SpotifyClient(None, None, session=session)
        with self.assertRaises(service_module.MusicError) as ctx:
            await client.fetch_track(service_module.TrackRef("spotify", "abc", "url"))
        self.assertIn("SPOTIFY_CLIENT_ID", ctx.exception.message)

    async def test_not_found(self):
        session = FakeSession(
            post_response=FakeResponse(200, {"access_token": "t", "expires_in": 3600}),
            get_response=FakeResponse(404, {}),
        )
        client = service_module.SpotifyClient("id", "secret", session=session)
        with self.assertRaises(service_module.MusicError) as ctx:
            await client.fetch_track(service_module.TrackRef("spotify", "abc", "url"))
        self.assertIn("не найден", ctx.exception.message)

    async def test_bad_token_response(self):
        session = FakeSession(post_response=FakeResponse(400, {}))
        client = service_module.SpotifyClient("id", "secret", session=session)
        with self.assertRaises(service_module.MusicError):
            await client.fetch_track(service_module.TrackRef("spotify", "abc", "url"))


class YandexTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_track_metadata(self):
        session = FakeSession(
            get_response=FakeResponse(
                200,
                {
                    "result": [
                        {
                            "title": "Песня",
                            "artists": [{"name": "Исполнитель"}],
                            "durationMs": 180000,
                            "coverUri": "avatars.yandex.net/x/%%",
                        }
                    ]
                },
            )
        )
        client = service_module.YandexClient("token", session=session)
        info = await client.fetch_track(service_module.TrackRef("yandex", "1", "url"))
        self.assertEqual(info.title, "Песня")
        self.assertEqual(info.artists, "Исполнитель")
        self.assertEqual(info.duration_sec, 180)
        self.assertIn("400x400", info.cover_url)

    async def test_page_fallback_without_token(self):
        html = (
            '<meta property="og:title" content="Исполнитель — Песня">'
            '<meta property="og:image" content="http://img">'
        )
        session = FakeSession(get_response=FakeResponse(200, {"__html__": html}))
        client = service_module.YandexClient(None, session=session)
        info = await client.fetch_track(service_module.TrackRef("yandex", "1", "url"))
        self.assertEqual(info.title, "Песня")
        self.assertEqual(info.artists, "Исполнитель")
        self.assertEqual(info.cover_url, "http://img")

    async def test_page_without_title_asks_for_token(self):
        session = FakeSession(get_response=FakeResponse(200, {"__html__": "<html></html>"}))
        client = service_module.YandexClient(None, session=session)
        with self.assertRaises(service_module.MusicError) as ctx:
            await client.fetch_track(service_module.TrackRef("yandex", "1", "url"))
        self.assertIn("YANDEX_MUSIC_TOKEN", ctx.exception.message)

    async def test_rejected_token(self):
        session = FakeSession(get_response=FakeResponse(401, {}))
        client = service_module.YandexClient("bad", session=session)
        with self.assertRaises(service_module.MusicError) as ctx:
            await client.fetch_track(service_module.TrackRef("yandex", "1", "url"))
        self.assertIn("токен", ctx.exception.message.lower())


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.file = os.path.join(self.tmp, "track.mp3")
        with open(self.file, "wb") as handle:
            handle.write(b"x" * 1024)

    def make_service(self, downloader):
        return service_module.MusicService(
            spotify=service_module.SpotifyClient(None, None),
            yandex=service_module.YandexClient(None),
            max_file_mb=49,
            temp_dir=self.tmp,
            downloader=downloader,
        )

    async def test_download_returns_file(self):
        downloader = MagicMock(return_value={"path": self.file, "title": "t", "duration": 5})
        service = self.make_service(downloader)
        info = service_module.TrackInfo(title="Song", artists="Artist")
        audio = await service.download(info)
        self.assertEqual(audio.path, self.file)
        self.assertEqual(audio.title, "Song")
        self.assertEqual(audio.performer, "Artist")
        self.assertEqual(downloader.call_args.args[0], "Artist Song")

    async def test_download_rejects_large_file(self):
        downloader = MagicMock(return_value={"path": self.file, "title": "t"})
        service = service_module.MusicService(
            spotify=service_module.SpotifyClient(None, None),
            yandex=service_module.YandexClient(None),
            max_file_mb=0,  # любой файл больше лимита
            temp_dir=self.tmp,
            downloader=downloader,
        )
        with self.assertRaises(service_module.MusicError) as ctx:
            await service.download(service_module.TrackInfo(title="S", artists="A"))
        self.assertIn("лимита", ctx.exception.message)
        self.assertFalse(os.path.exists(self.file))

    async def test_downloader_failure_is_user_friendly(self):
        downloader = MagicMock(side_effect=RuntimeError("boom"))
        service = self.make_service(downloader)
        with self.assertRaises(service_module.MusicError) as ctx:
            await service.download(service_module.TrackInfo(title="S", artists="A"))
        self.assertIn("Не удалось скачать", ctx.exception.message)

    async def test_fetch_combines_steps(self):
        class FakeSpotify:
            async def fetch_track(self, ref):
                return service_module.TrackInfo(title="T", artists="A")

        downloader = MagicMock(return_value={"path": self.file, "title": "t"})
        service = service_module.MusicService(
            spotify=FakeSpotify(),
            yandex=service_module.YandexClient(None),
            max_file_mb=49,
            temp_dir=self.tmp,
            downloader=downloader,
        )
        audio = await service.fetch(service_module.TrackRef("spotify", "1", "u"))
        self.assertEqual(audio.title, "T")


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    def message(self, text=""):
        return SimpleNamespace(
            text=text,
            from_user=SimpleNamespace(id=5, first_name="Alice"),
            chat=SimpleNamespace(id=1, type="private"),
            answer=AsyncMock(),
            answer_audio=AsyncMock(),
        )

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.file = os.path.join(self.tmp, "a.mp3")
        with open(self.file, "wb") as handle:
            handle.write(b"x" * 64)
        music_module._last_request.clear()

    async def test_no_link_shows_usage(self):
        msg = self.message("песня")
        with patch.object(music_module, "extract_link", return_value=None):
            await music_module.handle_music(msg)
        self.assertIn("Музыка", msg.answer.await_args.args[0])

    async def test_success_sends_audio(self):
        status = SimpleNamespace(delete=AsyncMock())
        msg = self.message("песня https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC")
        msg.answer = AsyncMock(return_value=status)

        audio = service_module.AudioFile(
            path=self.file, title="Song", performer="Artist", duration_sec=10
        )
        fake = SimpleNamespace(fetch=AsyncMock(return_value=audio))

        with patch.object(music_module, "get_service", return_value=fake), \
             patch.object(music_module, "_last_request", {}):
            await music_module.handle_music(msg)

        msg.answer_audio.assert_awaited_once()
        self.assertEqual(msg.answer_audio.await_args.kwargs["title"], "Song")
        self.assertFalse(os.path.exists(self.file))  # временный файл удалён

    async def test_cooldown_blocks_second_request(self):
        msg = self.message("песня https://music.yandex.ru/track/1")
        music_module._last_request[5] = __import__("time").monotonic()
        with patch.object(music_module, "extract_link", return_value="https://music.yandex.ru/track/1"):
            await music_module.handle_music(msg)
        self.assertIn("Подожди", msg.answer.await_args.args[0])

    async def test_music_error_is_shown_to_user(self):
        status = SimpleNamespace(delete=AsyncMock())
        msg = self.message("песня https://music.yandex.ru/track/1")
        msg.answer = AsyncMock(return_value=status)
        fake = SimpleNamespace(
            fetch=AsyncMock(side_effect=service_module.MusicError("Нет токена"))
        )
        with patch.object(music_module, "get_service", return_value=fake), \
             patch.object(music_module, "_last_request", {}):
            await music_module.handle_music(msg)
        # Первый вызов — статус, второй — текст ошибки.
        self.assertEqual(msg.answer.await_count, 2)
        self.assertIn("Нет токена", msg.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()