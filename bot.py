import asyncio
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import FSInputFile, Message
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PROXY_URL = os.getenv("PROXY", "").strip()
PORT = int(os.getenv("PORT", "7860"))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set! Add it in Hugging Face Space Secrets.")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("tg_downloader_bot")

# Telegram Bot API file upload limit (50 MB)
MAX_FILE_SIZE_BYTES = 49 * 1024 * 1024

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")

URL_PATTERN = re.compile(
    r"https?://(?:www\.|m\.|vm\.|vt\.)?"
    r"(?:youtube\.com/(?:shorts/|watch\?v=)|youtu\.be/|tiktok\.com/)"
    r"[^\s]+",
    re.IGNORECASE,
)

# Format selectors ordered from highest quality (up to 4K) to smaller fallbacks
FORMAT_CANDIDATES = [
    "bestvideo[height<=2160][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=2160]+bestaudio/best[height<=2160]/best",
    "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
    "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
    "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480]+bestaudio/best[height<=480]/best",
]


def _download_with_ytdlp(url: str, output_dir: str, fmt: str) -> tuple[Path, dict]:
    """Blocking yt-dlp download helper executed in a thread pool."""
    outtmpl = os.path.join(output_dir, "%(id)s.%(ext)s")
    ydl_opts = {
        "format": fmt,
        "outtmpl": outtmpl,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "nocolor": True,
        "retries": 5,
        "extractor_retries": 3,
        "fragment_retries": 5,
        "socket_timeout": 30,
        "geo_bypass": True,
        "extractor_args": {
            "youtube": {
                "player_client": ["ios", "android", "web"],
            }
        },
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        },
    }
    if PROXY_URL:
        ydl_opts["proxy"] = PROXY_URL

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            raise RuntimeError("Не удалось получить информацию о видео.")

        expected = Path(ydl.prepare_filename(info))
        mp4_candidate = expected.with_suffix(".mp4")
        if mp4_candidate.exists():
            return mp4_candidate, info
        if expected.exists():
            return expected, info

        files = list(Path(output_dir).glob("*"))
        if files:
            return max(files, key=lambda p: p.stat().st_size), info

        raise FileNotFoundError("Скачанный файл не найден.")


async def download_video(url: str, output_dir: str) -> tuple[Path, dict, bool]:
    """
    Tries downloading in up to 4K first. If the file exceeds Telegram's 50 MB limit,
    retries with lower resolutions until it fits.
    """
    last_info = {}
    for idx, fmt in enumerate(FORMAT_CANDIDATES):
        for p in Path(output_dir).glob("*"):
            try:
                p.unlink()
            except OSError:
                pass

        file_path, info = await asyncio.to_thread(_download_with_ytdlp, url, output_dir, fmt)
        last_info = info
        size = file_path.stat().st_size
        logger.info(
            "Downloaded %s (%sx%s, %.2f MB) [tier %d]",
            file_path.name,
            info.get("width"),
            info.get("height"),
            size / (1024 * 1024),
            idx,
        )
        if size <= MAX_FILE_SIZE_BYTES:
            return file_path, info, idx > 0

    raise RuntimeError(
        "Видео слишком большое для отправки через Telegram (лимит бота — 50 МБ) "
        f"даже в минимальном качестве ({last_info.get('title', 'video')})."
    )


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Привет! Отправь мне ссылку на **YouTube Shorts** или **TikTok** "
        "(или обычное видео с YouTube), и я скачаю его в максимальном качестве до **4K**.",
        parse_mode="Markdown",
    )


@dp.message(F.text)
async def handle_url(message: Message) -> None:
    text = message.text or ""
    match = URL_PATTERN.search(text)
    if not match:
        await message.answer(
            "Не нашёл ссылку на YouTube, YouTube Shorts или TikTok. Отправь корректную ссылку."
        )
        return

    url = match.group(0)
    status_msg = await message.answer("⏳ Скачиваю видео в максимальном качестве (до 4K)...")

    tmp_dir = tempfile.mkdtemp(prefix="tg_ytdlp_")
    try:
        file_path, info, downgraded = await download_video(url, tmp_dir)

        title = (info.get("title") or "video").strip()
        width = info.get("width")
        height = info.get("height")
        duration = info.get("duration")

        res_text = f"{width}x{height}" if width and height else "неизвестно"
        caption = f"🎬 {title}\n📐 Качество: {res_text}"
        if downgraded:
            caption += "\nℹ️ Оригинал был >50 МБ (лимит Telegram), отправлено в лучшем подходящем качестве."
        if len(caption) > 1024:
            caption = caption[:1020] + "..."

        await status_msg.edit_text("📤 Отправляю видео...")

        video_file = FSInputFile(str(file_path))
        await message.answer_video(
            video=video_file,
            caption=caption,
            width=int(width) if width else None,
            height=int(height) if height else None,
            duration=int(duration) if duration else None,
            supports_streaming=True,
        )
        await status_msg.delete()

    except yt_dlp.utils.DownloadError as e:
        clean_err = ANSI_ESCAPE_RE.sub("", str(e)).strip()
        logger.warning("yt-dlp download error for %s: %s", url, clean_err)
        await status_msg.edit_text(f"❌ Не удалось скачать видео:\n{clean_err}")
    except Exception as e:
        logger.exception("Error processing %s", url)
        await status_msg.edit_text(f"❌ Ошибка: {e}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def start_health_server() -> web.AppRunner:
    """Minimal HTTP server so Hugging Face Spaces sees the container as healthy."""
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="OK - TG Video Downloader Bot is running")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Health server listening on port %d", PORT)
    return runner


async def main() -> None:
    runner = await start_health_server()
    bot = Bot(token=BOT_TOKEN)
    logger.info("Bot started. Polling...")
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
