from dotenv import load_dotenv
load_dotenv(dotenv_path=__import__('pathlib').Path(__file__).resolve().parent / '.env')
import asyncio
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import asyncio
import html
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

# ---------------------------------------------------------
# Multi-OTT Telegram Downloader
# Uses yt-dlp only for streams that the installed extractor
# or generic extractor can legitimately access.
# It does not bypass DRM, subscriptions, or access controls.
# ---------------------------------------------------------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(message)s",
)
LOGGER = logging.getLogger("multi-ott-bot")

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

QUALITIES = [240, 360, 480, 720, 1080]
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "downloads"))
THUMB_DIR = Path(os.getenv("THUMB_DIR", "thumbnails"))
MAX_TITLE_LENGTH = 150

USER_JOBS = {}          # user_id -> job information
CANCEL_REQUESTS = set()
ACTIVE_DOWNLOADS = set()


def validate_config():
    missing = []
    if not API_ID:
        missing.append("API_ID")
    if not API_HASH:
        missing.append("API_HASH")
    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")
    if missing:
        raise RuntimeError("Missing environment variables: " + ", ".join(missing))


def get_cookie_file():
    candidate = os.getenv("COOKIES_FILE", os.getenv("SUNNXT_COOKIES", "")).strip()
    if candidate and Path(candidate).is_file() and Path(candidate).stat().st_size:
        return candidate
    if Path("cookies.txt").is_file() and Path("cookies.txt").stat().st_size:
        return "cookies.txt"
    return None


def is_supported_url(url):
    """Accept ordinary HTTP(S) URLs; yt-dlp decides whether an extractor exists."""
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except Exception:
        return False


def provider_name(url):
    host = (urlparse(url).hostname or "video site").lower()
    host = host.removeprefix("www.")
    return host.split(".")[0].replace("-", " ").title()


def sanitize_filename(value):
    value = re.sub(r'[\\/:*?"<>|]+', "_", str(value or "OTT_Video"))
    value = re.sub(r"[\x00-\x1f]+", "", value)
    value = re.sub(r"\s+", " ", value).strip(" ._")
    return (value[:MAX_TITLE_LENGTH] or "SunNXT_Video")


def get_base_ydl_opts(cookie_file=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "continuedl": True,
        "overwrites": False,
        "ignoreerrors": False,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        },
    }
    if cookie_file:
        opts["cookiefile"] = cookie_file
    return opts


def build_quality_keyboard():
    rows = []
    for index in range(0, len(QUALITIES), 2):
        rows.append([
            InlineKeyboardButton(
                f"🎬 {quality}p",
                callback_data=f"sn_video|{quality}",
            )
            for quality in QUALITIES[index:index + 2]
        ])
    rows.append([
        InlineKeyboardButton("🎵 MP3 Audio", callback_data="sn_mp3")
    ])
    return InlineKeyboardMarkup(rows)


def build_cancel_keyboard(user_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✖️ Cancel Download", callback_data=f"sn_cancel|{user_id}")
    ]])


def clean_error(error):
    return re.sub(r"\x1b\[[0-9;]*m", "", str(error or "")).strip()


def progress_bar(percent):
    try:
        value = max(0, min(100, float(str(percent).replace("%", ""))))
    except (TypeError, ValueError):
        value = 0
    filled = int(value // 10)
    return "█" * filled + "░" * (10 - filled)


def progress_hook(client, status_message, user_id, label):
    last_update = [0.0]

    def hook(data):
        if user_id in CANCEL_REQUESTS:
            raise yt_dlp.utils.DownloadError("Download cancelled by user")

        if data.get("status") not in ("downloading", "finished"):
            return

        now = time.time()
        if data.get("status") != "finished" and now - last_update[0] < 2.5:
            return

        percent = "100%" if data.get("status") == "finished" else clean_error(
            data.get("_percent_str", "0%")
        )
        speed = clean_error(data.get("_speed_str", "N/A"))
        eta = clean_error(data.get("_eta_str", "N/A"))
        text = (
            f"📥 <b>{html.escape(label)}</b>\n\n"
            f"<code>[{progress_bar(percent)}]</code> <b>{html.escape(percent)}</b>\n"
            f"🚀 <b>Speed:</b> <code>{html.escape(speed)}</code>\n"
            f"⏱️ <b>ETA:</b> <code>{html.escape(eta)}</code>"
        )

        async def update_message():
            try:
                await status_message.edit_text(
                    text,
                    reply_markup=build_cancel_keyboard(user_id),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

        try:
            asyncio.run_coroutine_threadsafe(update_message(), client.loop)
        except Exception:
            pass
        last_update[0] = now

    return hook


def resolve_downloaded_file(ydl, info, output_template):
    for item in info.get("requested_downloads") or []:
        candidate = item.get("filepath") or item.get("_filename")
        if candidate and os.path.isfile(candidate):
            return candidate

    candidate = info.get("_filename") or ydl.prepare_filename(info)
    if candidate and os.path.isfile(candidate):
        return candidate

    stem = os.path.splitext(candidate or output_template)[0]
    for extension in (".mp4", ".mkv", ".webm", ".mov", ".m4a", ".mp3"):
        path = stem + extension
        if os.path.isfile(path):
            return path
    return candidate


def download_thumbnail(url, user_id):
    if not url:
        return None
    try:
        import requests
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        path = THUMB_DIR / f"sun_{user_id}_{int(time.time())}.jpg"
        response = requests.get(url, timeout=15, headers={
            "User-Agent": "Mozilla/5.0"
        })
        response.raise_for_status()
        path.write_bytes(response.content)
        if path.stat().st_size:
            return str(path)
    except Exception as error:
        LOGGER.warning("Thumbnail download failed: %s", error)
    return None


def generate_thumbnail(video_path, user_id):
    try:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        path = THUMB_DIR / f"sun_auto_{user_id}.jpg"
        subprocess.run(
            [
                "ffmpeg", "-y", "-ss", "00:00:05", "-i", video_path,
                "-frames:v", "1", "-q:v", "2", str(path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        return str(path) if path.is_file() and path.stat().st_size else None
    except Exception:
        return None


def get_duration(file_path):
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
                file_path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        return max(0, int(float(result.stdout.strip()))) if result.stdout.strip() else 0
    except Exception:
        return 0


def final_filename(downloaded_path, title, label):
    extension = Path(downloaded_path).suffix or ".mkv"
    clean_title = sanitize_filename(title)
    tag = f".{label}.WEB-DL"
    if not clean_title.lower().endswith(tag.lower()):
        clean_title += tag
    return str(Path(downloaded_path).with_name(clean_title + extension))


def register_handlers(app):
    @app.on_message(filters.private & filters.command("start"))
    async def start_command(client, message):
        await message.reply_text(
            "👋 <b>Welcome to Multi-OTT Downloader!</b>\n\n"
            "Send a supported video or playlist link to check whether yt-dlp can access it.\n"
            "Choose a video quality or MP3 when formats are available.\n\n"
            "Use /help to see commands.",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.private & filters.command("help"))
    async def help_command(client, message):
        await message.reply_text(
            "📖 <b>Commands</b>\n"
            "/start - Start the bot\n"
            "/help - Show help\n"
            "/about - About this bot\n"
            "/ping - Check bot response\n"
            "/cancel - Cancel your active download\n\n"
            "Place an authorized Netscape-format cookies.txt beside bot.py, or set COOKIES_FILE.\n\n"
            "📥 <b>How to use</b>\n"
            "1. Send a supported video URL.\n"
            "2. Wait for video information.\n"
            "3. Select an available quality or MP3.\n\n"
            "Supported sites depend on the installed yt-dlp extractors. Cookies only help with content your account is authorized to access. DRM-protected or otherwise restricted streams are not supported.",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.private & filters.command("about"))
    async def about_command(client, message):
        await message.reply_text(
            "🎬 <b>Multi-OTT Downloader</b>\n"
            "Powered by Pyrogram and yt-dlp. Supports sites available to yt-dlp.\n"
            "Supports available video formats, progress updates, cancellation "
            "and Telegram uploads.",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.private & filters.command("ping"))
    async def ping_command(client, message):
        await message.reply_text("🏓 <b>Pong!</b> Bot is online.", parse_mode=ParseMode.HTML)

    @app.on_message(filters.private & filters.command("cancel"))
    async def cancel_command(client, message):
        user_id = message.from_user.id
        if user_id not in ACTIVE_DOWNLOADS:
            await message.reply_text("ℹ️ You have no active download.")
            return
        CANCEL_REQUESTS.add(user_id)
        await message.reply_text("⏳ Cancellation requested...")

    @app.on_callback_query(filters.regex(r"^sn_cancel\|"))
    async def cancel_callback(client, query: CallbackQuery):
        try:
            target_id = int(query.data.split("|", 1)[1])
        except (ValueError, IndexError):
            await query.answer("Invalid request.", show_alert=True)
            return
        if query.from_user.id != target_id:
            await query.answer("This download belongs to another user.", show_alert=True)
            return
        if target_id not in ACTIVE_DOWNLOADS:
            await query.answer("No active download.", show_alert=True)
            return
        CANCEL_REQUESTS.add(target_id)
        await query.answer("Cancellation requested.")

    @app.on_message(
        filters.private
        & filters.text
        & filters.regex(r"https?://[^\s]+")
    )
    async def handle_link(client, message):
        user_id = message.from_user.id
        match = re.search(r"https?://[^\s]+", message.text or "")
        if not match:
            return

        url = match.group(0).rstrip(".,)")
        if not is_supported_url(url):
            return

        if user_id in ACTIVE_DOWNLOADS:
            await message.reply_text("⚠️ You already have an active download. Use /cancel first.")
            return

        status = await message.reply_text(f"⏳ Checking {html.escape(provider_name(url))} link with yt-dlp...")
        try:
            cookie_file = get_cookie_file()
            opts = get_base_ydl_opts(cookie_file)
            opts["skip_download"] = True

            def extract_info():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(url, download=False)

            info = await asyncio.to_thread(extract_info)
            if not info:
                raise RuntimeError("No video information was returned.")

            title = info.get("title") or "SunNXT Video"
            thumbnail_url = info.get("thumbnail")
            if not thumbnail_url and info.get("thumbnails"):
                thumbnail_url = info["thumbnails"][-1].get("url")

            USER_JOBS[user_id] = {
                "url": url,
                "title": title,
                "thumbnail_url": thumbnail_url,
                "cookie_file": cookie_file,
            }

            caption = (
                f"🎬 <b>{html.escape(title)}</b>\n\n"
                "👇 <b>Select video quality or audio:</b>\n"
                "<i>Only formats actually provided by the source can be downloaded.</i>"
            )
            keyboard = build_quality_keyboard()
            thumb = await asyncio.to_thread(download_thumbnail, thumbnail_url, user_id)

            if thumb:
                try:
                    await message.reply_photo(
                        photo=thumb,
                        caption=caption,
                        reply_markup=keyboard,
                        parse_mode=ParseMode.HTML,
                    )
                    await status.delete()
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass
                    return
                except Exception:
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass

            await status.edit_text(
                caption, reply_markup=keyboard, parse_mode=ParseMode.HTML
            )

        except Exception as error:
            LOGGER.exception("Sun NXT link check failed")
            reason = clean_error(error)
            await status.edit_text(
                "❌ <b>Could not read this link.</b>\n\n"
                f"<code>{html.escape(reason[:900])}</code>\n\n"
                "The link may require an authorized cookies.txt file, may be "
                "unsupported by yt-dlp, or may use DRM/restricted streaming.",
                parse_mode=ParseMode.HTML,
            )

    async def process_download(client, query, mode, quality=None):
        user_id = query.from_user.id
        job = USER_JOBS.get(user_id)
        if not job:
            await query.answer("Link expired. Send the link again.", show_alert=True)
            return
        if user_id in ACTIVE_DOWNLOADS:
            await query.answer("A download is already running.", show_alert=True)
            return

        ACTIVE_DOWNLOADS.add(user_id)
        CANCEL_REQUESTS.discard(user_id)
        try:
            await query.answer()
        except Exception:
            pass

        try:
            await query.message.delete()
        except Exception:
            pass

        label = "MP3 Audio" if mode == "mp3" else f"{quality}p"
        status = await client.send_message(
            query.message.chat.id,
            f"⏳ Preparing {html.escape(provider_name(job['url']))} {label} download...",
            reply_markup=build_cancel_keyboard(user_id),
        )

        downloaded_path = None
        final_path = None
        generated_thumb = None
        downloaded_thumb = None

        try:
            DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
            title = sanitize_filename(job.get("title"))
            output_template = str(DOWNLOAD_DIR / "%(title).150B.%(ext)s")
            opts = get_base_ydl_opts(job.get("cookie_file"))
            opts.update({
                "outtmpl": output_template,
                "progress_hooks": [
                    progress_hook(client, status, user_id, f"Downloading {label}")
                ],
            })

            if mode == "mp3":
                opts.update({
                    "format": "bestaudio/best",
                    "postprocessors": [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }],
                })
            else:
                opts.update({
                    "format": (
                        f"bestvideo[height<={quality}]+bestaudio/"
                        f"best[height<={quality}]/best"
                    ),
                    "merge_output_format": "mp4",
                })

            def do_download():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(job["url"], download=True)
                    path = resolve_downloaded_file(ydl, info, output_template)
                    if mode == "mp3" and path:
                        mp3_path = str(Path(path).with_suffix(".mp3"))
                        if os.path.isfile(mp3_path):
                            path = mp3_path
                    return path, info

            downloaded_path, info = await asyncio.to_thread(do_download)
            if user_id in CANCEL_REQUESTS:
                raise yt_dlp.utils.DownloadError("Download cancelled by user")
            if not downloaded_path or not os.path.isfile(downloaded_path):
                raise RuntimeError("Downloaded file was not found.")

            actual_title = info.get("title") or title
            final_path = final_filename(downloaded_path, actual_title, label)
            if os.path.abspath(downloaded_path) != os.path.abspath(final_path):
                if os.path.exists(final_path):
                    os.remove(final_path)
                os.replace(downloaded_path, final_path)
                downloaded_path = final_path

            await status.edit_text(
                "📤 <b>Download complete. Uploading to Telegram...</b>",
                reply_markup=build_cancel_keyboard(user_id),
                parse_mode=ParseMode.HTML,
            )

            file_name = os.path.basename(final_path)
            if mode == "mp3":
                await client.send_audio(
                    chat_id=query.message.chat.id,
                    audio=final_path,
                    title=actual_title[:64],
                    caption=f"🎵 <b>{html.escape(file_name)}</b>",
                    parse_mode=ParseMode.HTML,
                )
            else:
                downloaded_thumb = await asyncio.to_thread(
                    download_thumbnail, job.get("thumbnail_url"), user_id
                )
                if not downloaded_thumb:
                    generated_thumb = await asyncio.to_thread(
                        generate_thumbnail, final_path, user_id
                    )
                thumb = downloaded_thumb or generated_thumb
                await client.send_video(
                    chat_id=query.message.chat.id,
                    video=final_path,
                    file_name=file_name,
                    duration=get_duration(final_path),
                    thumb=thumb,
                    supports_streaming=True,
                    caption=(
                        f"🎬 <b>{html.escape(file_name)}</b>\n"
                        f"🎯 Quality: <b>{quality}p (maximum requested)</b>"
                    ),
                    parse_mode=ParseMode.HTML,
                )

            await status.delete()

        except Exception as error:
            cancelled = user_id in CANCEL_REQUESTS
            LOGGER.exception("Download failed for user %s", user_id)
            try:
                message = (
                    "❌ <b>Download cancelled.</b>"
                    if cancelled or "cancel" in str(error).lower()
                    else "❌ <b>Download failed.</b>\n\n"
                         f"<code>{html.escape(clean_error(error)[:900])}</code>"
                )
                await status.edit_text(message, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        finally:
            ACTIVE_DOWNLOADS.discard(user_id)
            CANCEL_REQUESTS.discard(user_id)
            USER_JOBS.pop(user_id, None)
            for temporary_path in (downloaded_path, final_path, downloaded_thumb, generated_thumb):
                if temporary_path:
                    try:
                        path_obj = Path(temporary_path)
                        if path_obj.is_file():
                            path_obj.unlink()
                    except OSError:
                        pass

    @app.on_callback_query(filters.regex(r"^sn_video\|(?:240|360|480|720|1080)$"))
    async def video_callback(client, query: CallbackQuery):
        try:
            quality = int(query.data.split("|", 1)[1])
        except (ValueError, IndexError):
            await query.answer("Invalid quality selection.", show_alert=True)
            return
        await process_download(client, query, "video", quality)

    @app.on_callback_query(filters.regex(r"^sn_mp3$"))
    async def mp3_callback(client, query: CallbackQuery):
        await process_download(client, query, "mp3")


def main():
    validate_config()
    app = Client(
        "sunnxt_downloader_bot",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
    )
    register_handlers(app)
    LOGGER.info("Multi-OTT Downloader bot starting...")
    app.run()


if __name__ == "__main__":
    main()