"""Музыкальный сервис: разбор ссылок, метаданные и получение аудиофайла.

Ссылка даёт только метаданные: ни Spotify, ни Яндекс не отдают аудио
по ссылке (DRM и закрытый API). Сам файл ищется через yt-dlp.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_OEMBED_URL = "https://open.spotify.com/oembed"
SPOTIFY_TRACK_URL = "https://api.spotify.com/v1/tracks/{track_id}"
YANDEX_TRACK_URL = "https://api.music.yandex.net/tracks/{track_id}"
YANDEX_PAGE_URL = "https://music.yandex.ru/track/{track_id}"

_SPOTIFY_PATTERNS = (
    re.compile(r"open\.spotify\.com/(?:intl-[a-z-]+/)?track/([A-Za-z0-9]{16,})"),
    re.compile(r"spotify:track:([A-Za-z0-9]{16,})"),
)
_YANDEX_PATTERNS = (
    re.compile(r"music\.yandex\.(?:ru|com|kz|by|uz)/album/\d+/track/(\d+)"),
    re.compile(r"music\.yandex\.(?:ru|com|kz|by|uz)/track/(\d+)"),
)


@dataclass(frozen=True)
class TrackRef:
    """Ссылка на трек: провайдер и его идентификатор."""

    provider: str  # "spotify" | "yandex"
    track_id: str
    url: str


@dataclass
class TrackInfo:
    """Данные трека для поиска и подписи к файлу."""

    title: str
    artists: str
    duration_sec: int | None = None
    cover_url: str | None = None
    provider: str | None = None

    @property
    def search_query(self) -> str:
        """Строка для поиска аудио."""
        artists = self.artists or ""
        return f"{artists} {self.title}".strip()


@dataclass
class AudioFile:
    """Готовый файл для отправки."""

    path: str
    title: str
    performer: str
    duration_sec: int | None = None
    thumb_path: str | None = None

    @property
    def size_mb(self) -> float:
        try:
            return os.path.getsize(self.path) / (1024 * 1024)
        except OSError:
            return 0.0


def parse_link(text: str | None) -> TrackRef | None:
    """Достаёт трек из ссылки Spotify или Яндекса. Возвращает None, если не распознал."""
    if not text:
        return None
    for pattern in _SPOTIFY_PATTERNS:
        match = pattern.search(text)
        if match:
            return TrackRef("spotify", match.group(1), match.group(0))
    for pattern in _YANDEX_PATTERNS:
        match = pattern.search(text)
        if match:
            return TrackRef("yandex", match.group(1), match.group(0))
    return None


class MusicError(Exception):
    """Ошибка, текст которой можно показать пользователю."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _split_display_title(text: str) -> tuple[str, str]:
    """Разбирает строку вида «Исполнитель — Название» на две части."""
    cleaned = text.strip()
    for separator in (" — ", " – ", " - "):
        if separator in cleaned:
            left, right = cleaned.split(separator, 1)
            if left.strip() and right.strip():
                return right.strip(), left.strip()
    return cleaned, ""


def _meta_content(html: str, prop: str) -> str | None:
    """Достаёт content у meta-тега по свойству."""
    pattern = re.compile(
        r'<meta[^>]+(?:property|name)=["\']' + re.escape(prop) + r'["\'][^>]*content=["\']([^"\']+)',
        re.IGNORECASE,
    )
    match = pattern.search(html)
    if match:
        return match.group(1)
    pattern = re.compile(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']' + re.escape(prop),
        re.IGNORECASE,
    )
    match = pattern.search(html)
    return match.group(1) if match else None


def _html_title(html: str) -> str | None:
    match = re.search(r"<title[^>]*>([^<]+)</title>", html, re.IGNORECASE)
    return match.group(1).strip() if match else None


class SpotifyClient:
    """Метаданные Spotify через client credentials (ID + секрет приложения)."""

    def __init__(
        self,
        client_id: str | None,
        client_secret: str | None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._session = session
        self._token: str | None = None
        self._token_expires_at = 0.0

    @property
    def configured(self) -> bool:
        return bool(self._client_id and self._client_secret)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _fetch_oembed(self, ref: TrackRef) -> TrackInfo:
        """Публичные метаданные без ID и секрета приложения.

        Сначала читаем страницу трека: там есть и исполнитель, и обложка.
        Если страница не отдала теги — используем лёгкий oEmbed.
        """
        session = await self._get_session()
        url = f"https://open.spotify.com/track/{ref.track_id}"
        title = artists = cover = None

        try:
            async with session.get(
                url, headers={"User-Agent": "Mozilla/5.0 (compatible; MellisaBot/1.0)"}
            ) as response:
                if response.status == 200:
                    page = await response.text()
                    title = _meta_content(page, "og:title")
                    description = _meta_content(page, "og:description") or ""
                    cover = _meta_content(page, "og:image")
                    first_part = description.split("·")[0].strip()
                    if first_part and first_part.lower() != "song":
                        artists = first_part
        except aiohttp.ClientError as error:
            logger.debug("Spotify: страница трека недоступна: %s", error)

        if not title:
            try:
                async with session.get(
                    SPOTIFY_OEMBED_URL, params={"url": url}
                ) as response:
                    if response.status != 200:
                        raise MusicError(
                            "Не удалось прочитать трек Spotify. Задайте "
                            "SPOTIFY_CLIENT_ID и SPOTIFY_CLIENT_SECRET."
                        )
                    payload = await response.json()
            except aiohttp.ClientError as error:
                raise MusicError(
                    "Spotify недоступен. Попробуйте позже или задайте ключи приложения."
                ) from error
            parsed_title, parsed_artists = _split_display_title(payload.get("title") or "")
            title = parsed_title
            artists = artists or parsed_artists or payload.get("author_name")
            cover = cover or payload.get("thumbnail_url")

        if not title:
            raise MusicError(
                "Не удалось прочитать трек Spotify. Задайте SPOTIFY_CLIENT_ID "
                "и SPOTIFY_CLIENT_SECRET для надёжной работы."
            )
        return TrackInfo(
            title=title,
            artists=artists or "Неизвестный исполнитель",
            cover_url=cover,
            provider="spotify",
        )

    async def _access_token(self) -> str:
        if self._token and time.monotonic() < self._token_expires_at:
            return self._token
        session = await self._get_session()
        async with session.post(
            SPOTIFY_TOKEN_URL,
            data={"grant_type": "client_credentials"},
            auth=aiohttp.BasicAuth(self._client_id or "", self._client_secret or ""),
        ) as response:
            if response.status != 200:
                raise MusicError("Spotify не выдал токен: проверьте ID и секрет приложения.")
            payload = await response.json()
        self._token = payload.get("access_token")
        if not self._token:
            raise MusicError("Spotify вернул пустой токен.")
        self._token_expires_at = time.monotonic() + int(payload.get("expires_in", 3600)) - 60
        return self._token

    async def fetch_track(self, ref: TrackRef) -> TrackInfo:
        if not self.configured:
            return await self._fetch_oembed(ref)
        token = await self._access_token()
        session = await self._get_session()
        async with session.get(
            SPOTIFY_TRACK_URL.format(track_id=ref.track_id),
            headers={"Authorization": f"Bearer {token}"},
        ) as response:
            if response.status == 404:
                raise MusicError("Трек не найден в Spotify.")
            if response.status == 401:
                self._token = None
                raise MusicError("Spotify отклонил токен, попробуйте ещё раз.")
            if response.status != 200:
                raise MusicError(f"Spotify ответил кодом {response.status}.")
            payload = await response.json()

        artists = ", ".join(
            artist.get("name", "") for artist in payload.get("artists", []) if artist
        )
        images = payload.get("album", {}).get("images") or []
        cover = images[0].get("url") if images else None
        duration = payload.get("duration_ms")
        return TrackInfo(
            title=payload.get("name") or "Без названия",
            artists=artists or "Неизвестный исполнитель",
            duration_sec=int(duration / 1000) if duration else None,
            cover_url=cover,
            provider="spotify",
        )


class YandexClient:
    """Метаданные Яндекс.Музыки через неофициальный API."""

    def __init__(self, token: str | None, session: aiohttp.ClientSession | None = None):
        self._token = token
        self._session = session

    @property
    def configured(self) -> bool:
        return bool(self._token)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _fetch_page(self, ref: TrackRef) -> TrackInfo:
        """Без токена читаем og:title со страницы трека (работает не всегда)."""
        session = await self._get_session()
        async with session.get(
            YANDEX_PAGE_URL.format(track_id=ref.track_id),
            headers={"User-Agent": "Mozilla/5.0 (compatible; MellisaBot/1.0)"},
        ) as response:
            if response.status != 200:
                raise MusicError(
                    "Не удалось прочитать трек Яндекса. Задайте YANDEX_MUSIC_TOKEN."
                )
            page = await response.text()

        title = _meta_content(page, "og:title") or _html_title(page)
        if not title:
            raise MusicError(
                "Яндекс не отдал название трека. Задайте YANDEX_MUSIC_TOKEN."
            )
        track_title, artists = _split_display_title(title)
        return TrackInfo(
            title=track_title,
            artists=artists or "Неизвестный исполнитель",
            cover_url=_meta_content(page, "og:image"),
            provider="yandex",
        )

    async def fetch_track(self, ref: TrackRef) -> TrackInfo:
        if not self.configured:
            return await self._fetch_page(ref)
        session = await self._get_session()
        async with session.get(
            YANDEX_TRACK_URL.format(track_id=ref.track_id),
            headers={"Authorization": f"OAuth {self._token}"},
            params={"format": "json"},
        ) as response:
            if response.status == 404:
                raise MusicError("Трек не найден в Яндекс.Музыке.")
            if response.status in (401, 403):
                raise MusicError("Яндекс отклонил токен: он истёк или неверен.")
            if response.status != 200:
                raise MusicError(f"Яндекс ответил кодом {response.status}.")
            payload = await response.json()

        result = payload.get("result") or [{}]
        track = result[0] if result else {}
        artists = ", ".join(
            artist.get("name", "") for artist in track.get("artists", []) if artist
        )
        cover = None
        for size in ("400x400", "200x200", "100x100"):
            cover = (track.get("coverUri") or "").replace("%%", size)
            if cover:
                cover = f"https://{cover}"
                break
        return TrackInfo(
            title=track.get("title") or "Без названия",
            artists=artists or "Неизвестный исполнитель",
            duration_sec=int((track.get("durationMs") or 0) / 1000) or None,
            cover_url=cover,
            provider="yandex",
        )


def _extract_with_ytdlp(query: str, target_dir: str) -> dict[str, Any]:
    """Синхронная загрузка через yt-dlp: выполняется в отдельном потоке."""
    import yt_dlp  # импорт здесь, чтобы модуль работал без зависимости

    options = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(target_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch1",
        "max_filesize": 50 * 1024 * 1024,
    }
    if shutil.which("ffmpeg"):
        # С ffmpeg приводим к mp3; без него отдаём исходный контейнер.
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    else:
        options["format"] = "bestaudio[ext=m4a]/bestaudio/best"
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(query, download=True)
    if info is None:
        raise MusicError("Ничего не нашлось.")
    if "entries" in info:
        entries = info.get("entries") or []
        if not entries:
            raise MusicError("Ничего не нашлось.")
        info = entries[0]

    filepath = None
    for item in info.get("requested_downloads") or []:
        candidate = item.get("filepath")
        if candidate and os.path.exists(candidate):
            filepath = candidate
            break
    if filepath is None:
        base = os.path.splitext(ydl.prepare_filename(info))[0]
        for extension in (".mp3", ".m4a", ".opus", ".webm"):
            if os.path.exists(base + extension):
                filepath = base + extension
                break
    if not filepath or not os.path.exists(filepath):
        raise MusicError("Не удалось сохранить аудиофайл.")
    return {
        "path": filepath,
        "title": info.get("track") or info.get("title") or "Без названия",
        "duration": info.get("duration"),
        "thumb": info.get("thumbnail"),
    }


class MusicService:
    """Собирает метаданные и отдаёт аудиофайл."""

    def __init__(
        self,
        spotify: SpotifyClient,
        yandex: YandexClient,
        max_file_mb: int = 49,
        temp_dir: str | None = None,
        downloader=_extract_with_ytdlp,
    ) -> None:
        self.spotify = spotify
        self.yandex = yandex
        self.max_file_mb = max_file_mb
        self.temp_dir = temp_dir or tempfile.gettempdir()
        self._downloader = downloader

    async def close(self) -> None:
        await self.spotify.close()
        await self.yandex.close()

    async def resolve(self, ref: TrackRef) -> TrackInfo:
        """Метаданные по ссылке."""
        if ref.provider == "spotify":
            return await self.spotify.fetch_track(ref)
        if ref.provider == "yandex":
            return await self.yandex.fetch_track(ref)
        raise MusicError("Этот сервис пока не поддерживается.")

    async def download(self, info: TrackInfo) -> AudioFile:
        """Ищет и скачивает файл, укладываясь в лимит Telegram."""
        query = info.search_query
        if not query:
            raise MusicError("Не удалось определить название трека.")

        work_dir = Path(self.temp_dir) / "mellisa_music"
        work_dir.mkdir(parents=True, exist_ok=True)
        target = str(work_dir)

        try:
            payload = await asyncio.to_thread(self._downloader, query, target)
        except MusicError:
            raise
        except Exception as error:  # сеть, ffmpeg, блокировки YouTube
            logger.warning("yt-dlp не смог скачать '%s': %s", query, error)
            raise MusicError(
                "Не удалось скачать трек. Возможно, он недоступен для скачивания."
            ) from error

        size_mb = os.path.getsize(payload["path"]) / (1024 * 1024)
        if size_mb > self.max_file_mb:
            os.unlink(payload["path"])
            raise MusicError(
                f"Файл получился {size_mb:.1f} МБ — больше лимита {self.max_file_mb} МБ."
            )

        return AudioFile(
            path=payload["path"],
            title=info.title or payload.get("title") or "Без названия",
            performer=info.artists or "Неизвестный исполнитель",
            duration_sec=info.duration_sec or payload.get("duration"),
        )

    async def fetch(self, ref: TrackRef) -> AudioFile:
        """Полный цикл: метаданные по ссылке, затем файл."""
        info = await self.resolve(ref)
        return await self.download(info)


def cleanup_file(path: str | None) -> None:
    """Удаляет временный файл, если он есть."""
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass