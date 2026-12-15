"""Музыка: скачать трек по ссылке Spotify или Яндекс.Музыки."""

import logging
import time

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters.command import Command
from aiogram.types import FSInputFile, Message

from config import (
    MUSIC_COOLDOWN_SECONDS,
    MUSIC_MAX_FILE_MB,
    MUSIC_TEMP_DIR,
    SPOTIFY_CLIENT_ID,
    SPOTIFY_CLIENT_SECRET,
    YANDEX_MUSIC_TOKEN,
)
from routers.music_service import (
    MusicError,
    MusicService,
    SpotifyClient,
    YandexClient,
    cleanup_file,
    parse_link,
)

logger = logging.getLogger(__name__)

music_router = Router()

USAGE_TEXT = (
    "🎵 <b>Музыка</b>\n\n"
    "Пришли ссылку на трек — найду и отправлю файлом.\n\n"
    "<b>Поддерживаются:</b>\n"
    "• Spotify — <code>open.spotify.com/track/…</code>\n"
    "• Яндекс.Музыка — <code>music.yandex.ru/album/…/track/…</code>\n\n"
    "<b>Пример:</b>\n"
    "<code>песня https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC</code>\n\n"
    "<i>Файл собирается из доступных источников, поэтому качество "
    "и длительность могут отличаться от оригинала.</i>"
)

_service: MusicService | None = None
_last_request: dict[int, float] = {}


def get_service() -> MusicService:
    """Сервис создаётся один раз на процесс."""
    global _service
    if _service is None:
        _service = MusicService(
            spotify=SpotifyClient(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET),
            yandex=YandexClient(YANDEX_MUSIC_TOKEN),
            max_file_mb=MUSIC_MAX_FILE_MB,
            temp_dir=MUSIC_TEMP_DIR or None,
        )
    return _service


def reset_service(service: MusicService | None = None) -> None:
    """Подмена сервиса — используется тестами."""
    global _service
    _service = service


def check_cooldown(user_id: int) -> int:
    """Сколько секунд осталось ждать. 0 — можно запрашивать."""
    if MUSIC_COOLDOWN_SECONDS <= 0:
        return 0
    last = _last_request.get(user_id)
    if last is None:
        return 0
    remaining = MUSIC_COOLDOWN_SECONDS - (time.monotonic() - last)
    return max(0, int(remaining))


def mark_request(user_id: int) -> None:
    _last_request[user_id] = time.monotonic()


def extract_link(text: str | None) -> str | None:
    """Достаёт ссылку из текста сообщения."""
    if not text:
        return None
    for chunk in text.split():
        if parse_link(chunk):
            return chunk
    return None


@music_router.message(Command("music", "song", "песня", "музыка"))
@music_router.message(
    F.text.lower().regexp(r"^(песня|музыка|скачать песню|найди песню)\s")
)
async def handle_music(message: Message) -> None:
    """Обрабатывает ссылку и отправляет аудиофайл."""
    try:
        user_id = message.from_user.id
        link = extract_link(message.text)
        if not link:
            await message.answer(USAGE_TEXT)
            return

        remaining = check_cooldown(user_id)
        if remaining:
            await message.answer(f"⏳ Подожди {remaining} сек. перед следующим запросом.")
            return

        ref = parse_link(link)
        if ref is None:
            await message.answer(USAGE_TEXT)
            return

        status = await message.answer("🔎 Ищу трек…")
        mark_request(user_id)

        audio = None
        try:
            audio = await get_service().fetch(ref)

            await message.answer_audio(
                FSInputFile(audio.path),
                title=audio.title,
                performer=audio.performer,
                duration=audio.duration_sec,
                caption=f"🎵 {audio.title} — {audio.performer}",
            )
        finally:
            if audio is not None:
                cleanup_file(audio.path)

        try:
            await status.delete()
        except TelegramBadRequest:
            pass

    except MusicError as error:
        logger.info("Музыка: %s", error.message)
        await _safe_status_replace(message, f"😔 {error.message}")
    except Exception as error:
        logger.error(f"Ошибка в handle_music: {error}")
        await _safe_status_replace(message, "Не удалось получить трек. Попробуй позже.")


async def _safe_status_replace(message: Message, text: str) -> None:
    """Отвечает текстом, не падая на лимитах и удалённых сообщениях."""
    try:
        await message.answer(text)
    except TelegramBadRequest as error:
        logger.warning("Не удалось ответить в музыке: %s", error)