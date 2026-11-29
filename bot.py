import asyncio
import html
import logging
import os
import re
import subprocess
import time
from urllib.parse import urlparse

import requests
import yt_dlp
from hachoir.metadata import extractMetadata
from hachoir.parser import createParser
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

ZEE5_USER_URLS = {}
ZEE5_USER_THUMBNAILS = {}
ZEE5_CANCEL_REQUESTS = set()

# ആവശ്യമുള്ള ക്വാളിറ്റികൾ (240p മുതൽ 1080p വരെ)
ZEE5_QUALITIES = [240, 360, 480, 720, 1080]
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


def get_zee5_cookie_file():
    env_cookie = os.getenv("ZEE5_COOKIES", "").strip()
    if env_cookie and os.path.isfile(env_cookie) and os.path.getsize(env_cookie) > 0:
        return env_cookie
    if os.path.isfile("cookies.txt") and os.path.getsize("cookies.txt") > 0:
        return "cookies.txt"
    return None


def clean_ansi(text_val) -> str:
    return ANSI_ESCAPE_RE.sub("", str(text_val or "")).strip()


def build_zee5_buttons():
    rows = []
    for i in range(0, len(ZEE5_QUALITIES), 2):
        pair = ZEE5_QUALITIES[i : i + 2]
        rows.append([
            InlineKeyboardButton(f"📹 {q}p", callback_data=f"z5_vid|{q}")
            for q in pair
        ])
    # MP3 ഓഡിയോ ബട്ടൺ
    rows.append([
        InlineKeyboardButton("🎵 MP3 Audio", callback_data="z5_mp3")
    ])
    return InlineKeyboardMarkup(rows)


def sanitize_filename(name_str: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", str(name_str or "")).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:120] or "ZEE5_Video"


def fetch_title_from_webpage(url: str):
    cookie_file = get_zee5_cookie_file()
    cookies_dict = {}
    if cookie_file:
        try:
            with open(cookie_file, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if not line.strip() or line.startswith("#"):
                        continue
                    parts = line.strip().split("\t")
                    if len(parts) >= 7:
                        cookies_dict[parts[5]] = parts[6]
        except Exception:
            pass

    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.zee5.com/",
        }
        resp = requests.get(url, headers=headers, cookies=cookies_dict or None, timeout=8)
        if resp.status_code == 200 and resp.text:
            og_match = re.search(
                r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
                resp.text,
                re.IGNORECASE,
            )
            if og_match:
                return html.unescape(og_match.group(1)).strip()
            title_match = re.search(
                r"<title[^>]*>(.*?)</title>", resp.text, re.IGNORECASE | re.DOTALL
            )
            if title_match:
                raw_t = re.sub(r"\s+", " ", html.unescape(title_match.group(1))).strip()
                raw_t = re.split(r"\s*[|\-–—]\s*(?:ZEE5|Zee5)\b", raw_t, maxsplit=1)[0].strip()
                if raw_t:
                    return raw_t
    except Exception:
        pass
    return None


def extract_serial_name_from_url(url: str) -> str:
    try:
        path = urlparse(url).path or ""
        parts = [p for p in path.split("/") if p]
        for idx, part in enumerate(parts):
            if part.lower() in ("shows", "tv-shows", "series", "details", "movies") and idx + 1 < len(parts):
                candidate = parts[idx + 1]
                if not re.fullmatch(r"[\d\-]+", candidate):
                    words = [
                        w.capitalize()
                        for w in re.split(r"[-_]+", candidate)
                        if w and not w.isdigit()
                    ]
                    if words:
                        return " ".join(words)
    except Exception:
        pass
    return "ZEE5_Video"


def build_zee5_output_name(original_filename, custom_name, tag_label, info=None, url="", web_title=None):
    directory = os.path.dirname(original_filename) or "downloads"
    extension = os.path.splitext(original_filename)[1] or ".mkv"
    info = info or {}

    if custom_name:
        base = os.path.basename(custom_name.strip())
        if os.path.splitext(base)[1].lower() in {".mp4", ".mkv", ".webm", ".mov", ".mp3", ".m4a"}:
            base = os.path.splitext(base)[0]
        base = sanitize_filename(base)
    else:
        raw_title = (
            info.get("series")
            or info.get("show")
            or info.get("title")
            or web_title
            or os.path.splitext(os.path.basename(original_filename))[0]
            or extract_serial_name_from_url(url)
        )
        base = sanitize_filename(raw_title)

    if not base:
        base = "ZEE5_Video"

    suffix = f".{tag_label}.ZEE5.WEB-DL"
    if not base.lower().endswith(suffix.lower()):
        base = base + suffix
    return os.path.join(directory, base + extension)


def get_video_duration(file_path):
    try:
        parser = createParser(file_path)
        if parser:
            metadata = extractMetadata(parser)
            if metadata and metadata.has("duration"):
                return int(metadata.get("duration").seconds)
    except Exception:
        pass
    return 0


def download_thumbnail(thumbnail_url, user_id):
    os.makedirs("thumbnails", exist_ok=True)
    thumb_path = f"thumbnails/z5_thumb_{user_id}.jpg"
    try:
        response = requests.get(thumbnail_url, timeout=10)
        if response.status_code == 200:
            with open(thumb_path, "wb") as f:
                f.write(response.content)
            if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
                return thumb_path
    except Exception as e:
        logger.error(f"Error downloading ZEE5 thumbnail: {e}")
    return None


def generate_thumbnail(video_path, user_id):
    os.makedirs("thumbnails", exist_ok=True)
    thumb_path = f"thumbnails/z5_auto_{user_id}.jpg"
    try:
        cmd = [
            "ffmpeg",
            "-ss",
            "00:00:05",
            "-i",
            video_path,
            "-vframes",
            "1",
            "-q:v",
            "2",
            thumb_path,
            "-y",
        ]
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
            return thumb_path
    except Exception as e:
        logger.error(f"Error generating ZEE5 thumbnail: {e}")
    return None


def get_progress_bar(percentage):
    clean_pct_str = clean_ansi(percentage).replace("%", "").strip()
    match = re.search(r"(\d+(?:\.\d+)?)", clean_pct_str)
    try:
        pct = float(match.group(1)) if match else 0.0
    except Exception:
        pct = 0.0
    pct = max(0.0, min(100.0, pct))
    completed = 10 if pct >= 100.0 else int(pct // 10)
    completed = max(0, min(10, completed))
    return ("█" * completed) + ("░" * (10 - completed))


def get_progress_hook(client, message, user_id, title="Downloading"):
    last_update_time = 0

    def progress_hook(d):
        nonlocal last_update_time
        if user_id in ZEE5_CANCEL_REQUESTS:
            raise Exception("Task cancelled by user.")
        status = d.get("status")
        if status in ("downloading", "finished"):
            current_time = time.time()
            if status == "finished" or (current_time - last_update_time >= 2.5):
                raw_pct = "100.0%" if status == "finished" else d.get("_percent_str", "0%")
                percentage = clean_ansi(raw_pct) or ("100.0%" if status == "finished" else "0%")
                speed = clean_ansi(d.get("_speed_str", "N/A")) or "N/A"
                eta = clean_ansi(d.get("_eta_str", "00:00" if status == "finished" else "N/A")) or "N/A"
                bar = get_progress_bar(percentage)
                cancel_keyboard = InlineKeyboardMarkup([
                    [InlineKeyboardButton("✖️ Cancel Task", callback_data=f"z5_cancel_dl_{user_id}")]
                ])
                text = (
                    f"📥 <b>{html.escape(title)}...</b>\n\n"
                    f"<code>[{bar}]</code> <b>{html.escape(percentage)}</b>\n"
                    f"🚀 <b>Speed:</b> <code>{html.escape(speed)}</code>\n"
                    f"⏱️ <b>ETA:</b> <code>{html.escape(eta)}</code>"
                )
                try:
                    asyncio.run_coroutine_threadsafe(
                        message.edit_text(
                            text,
                            reply_markup=cancel_keyboard,
                            parse_mode=ParseMode.HTML,
                        ),
                        client.loop,
                    )
                except Exception:
                    pass
                last_update_time = current_time

    return progress_hook


def _resolve_downloaded_file(ydl, info, outtmpl_path):
    requested = info.get("requested_downloads") or []
    if requested:
        for item in requested:
            candidate = item.get("filepath") or item.get("_filename")
            if candidate and os.path.exists(candidate):
                return candidate
    candidate = info.get("_filename") or ydl.prepare_filename(info)
    if candidate and os.path.exists(candidate):
        return candidate
    stem = os.path.splitext(candidate or outtmpl_path)[0]
    for ext in (".mp4", ".mkv", ".webm", ".mov", ".m4a", ".mp3"):
        if os.path.exists(stem + ext):
            return stem + ext
    return candidate


def register_zee5_cookie_handlers(app: Client):
    @app.on_message(filters.private & filters.command("start"))
    async def start_cmd(client, message):
        await message.reply_text(
            "👋 ZEE5 വീഡിയോ ലിങ്ക് അയക്കുക (`cookies.txt` ഉപയോഗിച്ച് വീഡിയോ അല്ലെങ്കിൽ MP3 ഓഡിയോ ഡൗൺലോഡ് ചെയ്ത് ടെലിഗ്രാമിൽ അയക്കും)."
        )

    @app.on_callback_query(filters.regex("^z5_cancel_dl_"))
    async def cancel_zee5_task(client, callback_query: CallbackQuery):
        user_id = callback_query.from_user.id
        target_user_id = int(callback_query.data.split("_")[3])
        if user_id == target_user_id:
            ZEE5_CANCEL_REQUESTS.add(target_user_id)
            await callback_query.answer("⚠️ Task cancellation requested...", show_alert=True)
        else:
            await callback_query.answer("❌ You are not authorized to cancel this task!", show_alert=True)

    @app.on_message(filters.private & filters.regex(r"https?://[^\s]*zee5\.com"))
    async def handle_zee5_link(client, message):
        user_id = message.from_user.id
        text = (message.text or "").strip()
        cookie_file = get_zee5_cookie_file()

        if not cookie_file:
            await message.reply_text(
                "⚠️ <b>cookies.txt</b> (അല്ലെങ്കിൽ <code>ZEE5_COOKIES</code>) കണ്ടെത്തിയില്ല.\n"
                "ZEE5 കുക്കീസ് ഫയൽ ബോട്ടുള്ള ഫോൾഡറിൽ വയ്ക്കുക.",
                parse_mode=ParseMode.HTML,
            )
            return

        name_match = re.search(r"(?:^|\s)-n(?:\s+|=)(.+?)\s*$", text, flags=re.IGNORECASE)
        url_match = re.search(r"https?://[^\s]+", text)
        if not url_match:
            return

        url = url_match.group(0).rstrip(".,)")
        custom_name = re.sub(r"\s+", " ", name_match.group(1).strip()) if name_match else None

        status_msg = await message.reply_text("⏳ Fetching ZEE5 video info using cookies...")

        try:
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "noplaylist": True,
                "cookiefile": cookie_file,
                "nocheckcertificate": True,
            }

            def extract_info_fast():
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    return ydl.extract_info(url, download=False)

            info = await asyncio.to_thread(extract_info_fast)
            web_title = await asyncio.to_thread(fetch_title_from_webpage, url)
            title = info.get("series") or info.get("show") or info.get("title") or web_title or "ZEE5 Video"

            thumbnail_url = info.get("thumbnail")
            if not thumbnail_url and info.get("thumbnails"):
                thumbnail_url = info["thumbnails"][-1].get("url")

            ZEE5_USER_URLS[user_id] = {
                "url": url,
                "cookie_file": cookie_file,
                "custom_name": custom_name,
                "info": info,
                "web_title": web_title,
            }

            if thumbnail_url:
                thumb = await asyncio.to_thread(download_thumbnail, thumbnail_url, user_id)
                if thumb:
                    ZEE5_USER_THUMBNAILS[f"yt_{user_id}"] = thumb

            caption_text = (
                f"🎬 <b>{html.escape(str(title))}</b>\n\n"
                f"👇 <b>ക്വാളിറ്റി അല്ലെങ്കിൽ MP3 തിരഞ്ഞെടുക്കുക:</b>"
            )
            markup = build_zee5_buttons()

            if thumbnail_url:
                try:
                    await message.reply_photo(
                        photo=thumbnail_url,
                        caption=caption_text,
                        reply_markup=markup,
                        parse_mode=ParseMode.HTML,
                    )
                    await status_msg.delete()
                    return
                except Exception:
                    pass

            await status_msg.edit_text(caption_text, reply_markup=markup, parse_mode=ParseMode.HTML)

        except Exception as e:
            logger.exception("ZEE5 info error: %s", e)
            await status_msg.edit_text(
                f"❌ Could not fetch ZEE5 info.\n<code>{html.escape(clean_ansi(e)[:500])}</code>",
                parse_mode=ParseMode.HTML,
            )

    async def _process_download_and_upload(client, callback_query: CallbackQuery, mode: str, quality: int | None = None):
        user_id = callback_query.from_user.id
        user_data = ZEE5_USER_URLS.get(user_id)
        if not user_data:
            await callback_query.answer("❌ Link expired. Send the link again.", show_alert=True)
            return

        url = user_data["url"]
        cookie_file = user_data.get("cookie_file") or get_zee5_cookie_file()
        custom_name = user_data.get("custom_name")
        info_meta = user_data.get("info") or {}
        web_title = user_data.get("web_title")

        try:
            await callback_query.message.delete()
        except Exception:
            pass

        cancel_keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("✖️ Cancel Task", callback_data=f"z5_cancel_dl_{user_id}")]
        ])

        is_mp3 = mode == "mp3"
        label_text = "MP3 Audio" if is_mp3 else f"{quality}p"
        status_msg = await client.send_message(
            chat_id=callback_query.message.chat.id,
            text=f"⏳ Downloading ZEE5 ({label_text})...",
            reply_markup=cancel_keyboard,
        )

        filename = None
        thumb_path = None

        try:
            os.makedirs("downloads", exist_ok=True)
            outtmpl_path = "downloads/%(title)s.%(ext)s"

            if is_mp3:
                ydl_opts = {
                    "format": "bestaudio/best",
                    "outtmpl": outtmpl_path,
                    "noplaylist": True,
                    "cookiefile": cookie_file,
                    "nocheckcertificate": True,
                    "progress_hooks": [get_progress_hook(client, status_msg, user_id, "Extracting MP3")],
                    "postprocessors": [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }],
                }
            else:
                fmt = f"bestvideo[height<={quality}]+bestaudio/best[height<={quality}]/best"
                ydl_opts = {
                    "format": fmt,
                    "outtmpl": outtmpl_path,
                    "noplaylist": True,
                    "merge_output_format": "mkv",
                    "cookiefile": cookie_file,
                    "nocheckcertificate": True,
                    "progress_hooks": [get_progress_hook(client, status_msg, user_id, f"Downloading {quality}p")],
                }

            def do_dl():
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    if user_id in ZEE5_CANCEL_REQUESTS:
                        raise Exception("Task cancelled by user.")
                    inf = ydl.extract_info(url, download=True)
                    resolved = _resolve_downloaded_file(ydl, inf, outtmpl_path)
                    if is_mp3 and resolved:
                        mp3_file = os.path.splitext(resolved)[0] + ".mp3"
                        if os.path.isfile(mp3_file):
                            return mp3_file, inf
                    return resolved, inf

            filename, dl_info = await asyncio.to_thread(do_dl)
            if not filename or not os.path.isfile(filename):
                raise RuntimeError("Download failed. Check cookies or stream availability.")

            tag_label = "MP3" if is_mp3 else f"{quality}p"
            final_path = build_zee5_output_name(
                filename,
                custom_name,
                tag_label,
                info=dl_info or info_meta,
                url=url,
                web_title=web_title,
            )
            if os.path.abspath(filename) != os.path.abspath(final_path):
                if os.path.exists(final_path):
                    os.remove(final_path)
                os.rename(filename, final_path)
            filename = final_path

            await status_msg.edit_text("📤 Uploading to Telegram...", reply_markup=cancel_keyboard)
            file_name = os.path.basename(filename)

            if is_mp3:
                await client.send_audio(
                    chat_id=callback_query.message.chat.id,
                    audio=filename,
                    title=file_name,
                    caption=f"🎵 <b>{html.escape(file_name)}</b>",
                    parse_mode=ParseMode.HTML,
                )
            else:
                if f"yt_{user_id}" in ZEE5_USER_THUMBNAILS and os.path.exists(ZEE5_USER_THUMBNAILS[f"yt_{user_id}"]):
                    thumb_path = ZEE5_USER_THUMBNAILS[f"yt_{user_id}"]
                if not thumb_path or not os.path.exists(thumb_path):
                    thumb_path = generate_thumbnail(filename, user_id)

                duration = get_video_duration(filename)
                await client.send_video(
                    chat_id=callback_query.message.chat.id,
                    video=filename,
                    file_name=file_name,
                    duration=duration,
                    thumb=thumb_path,
                    caption=f"📹 <b>{html.escape(file_name)}</b>\n🎯 Quality: <b>{quality}p</b>",
                    parse_mode=ParseMode.HTML,
                )

            await status_msg.delete()

        except Exception as e:
            cancelled = user_id in ZEE5_CANCEL_REQUESTS or "cancelled" in str(e).lower()
            try:
                await status_msg.edit_text(
                    "❌ Task Cancelled successfully!" if cancelled else f"❌ Download failed: {html.escape(clean_ansi(e)[:600])}",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        finally:
            if filename and os.path.exists(filename):
                try:
                    os.remove(filename)
                except Exception:
                    pass
            if thumb_path and "thumbnails/z5_auto_" in thumb_path and os.path.exists(thumb_path):
                try:
                    os.remove(thumb_path)
                except Exception:
                    pass
            if f"yt_{user_id}" in ZEE5_USER_THUMBNAILS:
                try:
                    os.remove(ZEE5_USER_THUMBNAILS[f"yt_{user_id}"])
                    del ZEE5_USER_THUMBNAILS[f"yt_{user_id}"]
                except Exception:
                    pass
            ZEE5_CANCEL_REQUESTS.discard(user_id)

    @app.on_callback_query(filters.regex(r"^z5_vid\|"))
    async def z5_video_callback(client, callback_query: CallbackQuery):
        q = int(callback_query.data.split("|")[1])
        await _process_download_and_upload(client, callback_query, mode="video", quality=q)

    @app.on_callback_query(filters.regex(r"^z5_mp3$"))
    async def z5_mp3_callback(client, callback_query: CallbackQuery):
        await _process_download_and_upload(client, callback_query, mode="mp3", quality=None)


app = Client(
    "zee5_cookie_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
)

register_zee5_cookie_handlers(app)

if __name__ == "__main__":
    print("🤖 ZEE5 Cookie Downloader Bot started...")
    app.run()
