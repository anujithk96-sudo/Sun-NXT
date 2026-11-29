import asyncio
import html
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from dotenv import load_dotenv
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
log = logging.getLogger("ott_downloader")

API_ID = os.getenv("API_ID", "")
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN", "")
COOKIE_FILE = os.getenv("COOKIE_FILE", "cookies.txt").strip()
PROXY = os.getenv("PROXY", "").strip()
MANUAL_DRM_KEYS = os.getenv("MANUAL_DRM_KEYS", "").strip()
STREAM_ENGINE = os.getenv("STREAM_ENGINE", "auto").strip()

if not API_ID.isdigit() or not API_HASH or not BOT_TOKEN:
    raise RuntimeError("Set API_ID, API_HASH and BOT_TOKEN in .env or environment.")

app = Client(
    "ott_downloader_bot",
    api_id=int(API_ID),
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
)

DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

USER_URLS = {}
CANCEL_REQUESTS = set()
QUALITIES = [240, 360, 480, 720, 1080]
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m|\[\d+(?:;\d+)*m")


def clean_text(val, limit: int = 700) -> str:
    cleaned = ANSI_ESCAPE_RE.sub("", str(val or "")).strip()
    return html.escape(cleaned[:limit])


def sanitize_name(name_str: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", str(name_str or "")).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:120] or "OTT_Video"


def has_cookies(cookie_file: str = COOKIE_FILE) -> bool:
    return bool(cookie_file and os.path.isfile(cookie_file) and os.path.getsize(cookie_file) > 0)


def parse_sunnxt_url(url: str) -> dict:
    parsed = urlparse((url or "").strip())
    parts = [p for p in (parsed.path or "").split("/") if p]
    slug = parts[0] if parts else "SunNXT_Video"
    show_id = None
    content_id = None
    if "detail" in parts:
        idx = parts.index("detail")
        if len(parts) > idx + 1 and parts[idx + 1].isdigit():
            show_id = parts[idx + 1]
        if len(parts) > idx + 2 and parts[idx + 2].isdigit():
            content_id = parts[idx + 2]
    title = re.sub(r"\s+", " ", slug.replace("-", " ")).strip().title() or "SunNXT_Video"
    return {"title": title, "show_id": show_id, "content_id": content_id}


def detect_link_type(url: str) -> str:
    parsed = urlparse((url or "").strip())
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower()
    if path.endswith((".m3u8", ".mpd")) or ".m3u8" in path or ".mpd" in path:
        return "manifest"
    if "sunnxt.com" in host:
        return "sunnxt"
    return "standard"


def parse_drm_keys(raw: str = MANUAL_DRM_KEYS) -> list[tuple[str, str]]:
    keys = []
    for item in (raw or "").replace(";", ",").split(","):
        if ":" in item:
            kid, key = item.split(":", 1)
            kid, key = kid.strip(), key.strip()
            if kid and key:
                keys.append((kid, key))
    return keys


def quality_keyboard():
    rows = []
    for i in range(0, len(QUALITIES), 2):
        pair = QUALITIES[i : i + 2]
        rows.append([
            InlineKeyboardButton(f"📹 {q}p", callback_data=f"dl|{q}")
            for q in pair
        ])
    rows.append([InlineKeyboardButton("🎵 Audio MP3", callback_data="dl|mp3")])
    return InlineKeyboardMarkup(rows)


def get_progress_bar(pct_str: str) -> str:
    match = re.search(r"(\d+(?:\.\d+)?)", ANSI_ESCAPE_RE.sub("", str(pct_str or "")))
    pct = max(0.0, min(100.0, float(match.group(1)) if match else 0.0))
    done = 10 if pct >= 100.0 else int(pct // 10)
    return ("█" * done) + ("░" * (10 - done))


def make_progress_hook(client, msg, uid: int, label: str):
    last_edit = [0.0]

    def hook(d):
        if uid in CANCEL_REQUESTS:
            raise RuntimeError("Cancelled by user.")
        status = d.get("status")
        if status not in ("downloading", "finished"):
            return
        now = time.time()
        if status != "finished" and (now - last_edit[0] < 2.5):
            return
        last_edit[0] = now

        pct = "100.0%" if status == "finished" else (ANSI_ESCAPE_RE.sub("", str(d.get("_percent_str", "0%"))).strip() or "0%")
        speed = ANSI_ESCAPE_RE.sub("", str(d.get("_speed_str", "N/A"))).strip() or "N/A"
        eta = ANSI_ESCAPE_RE.sub("", str(d.get("_eta_str", "00:00" if status == "finished" else "N/A"))).strip() or "N/A"
        bar = get_progress_bar(pct)

        text = (
            f"📥 <b>{html.escape(label)}...</b>\n\n"
            f"<code>[{bar}]</code> <b>{html.escape(pct)}</b>\n"
            f"🚀 <b>Speed:</b> <code>{html.escape(speed)}</code>\n"
            f"⏱️ <b>ETA:</b> <code>{html.escape(eta)}</code>"
        )
        try:
            asyncio.run_coroutine_threadsafe(msg.edit_text(text, parse_mode=ParseMode.HTML), client.loop)
        except Exception:
            pass

    return hook


def run_stream_download(url: str, out_name: str, height: int | None = None) -> str | None:
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    safe = sanitize_name(out_name)
    keys = parse_drm_keys()
    valid_cookies = has_cookies()

    nm3u8 = shutil.which("N_m3u8DL-RE")
    ytdlp = shutil.which("yt-dlp")
    ffmpeg = shutil.which("ffmpeg")

    if STREAM_ENGINE in ("auto", "nm3u8dl") and nm3u8:
        cmd = [nm3u8, url, "--save-dir", str(DOWNLOAD_DIR), "--save-name", safe]
        if height:
            cmd += ["-sv", f'res="*":for=best:maxres={height}']
        if valid_cookies:
            try:
                hdr = Path(COOKIE_FILE).read_text(encoding="utf-8", errors="ignore").strip()
                if hdr:
                    cmd += ["-H", f"Cookie: {hdr}"]
            except Exception:
                pass
        for kid, key in keys:
            cmd += ["--key", f"{kid}:{key}"]
        if subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0:
            for ext in (".mkv", ".mp4", ".ts", ".webm"):
                p = DOWNLOAD_DIR / f"{safe}{ext}"
                if p.is_file() and p.stat().st_size > 0:
                    return str(p)

    if STREAM_ENGINE in ("auto", "yt-dlp") and ytdlp:
        fmt = f"bestvideo[height<={height}]+bestaudio/best[height<={height}]" if height else "bestvideo+bestaudio/best"
        cmd = [
            ytdlp,
            url,
            "-f",
            fmt,
            "--merge-output-format",
            "mp4",
            "-o",
            str(DOWNLOAD_DIR / f"{safe}.%(ext)s"),
        ]
        if PROXY:
            cmd += ["--proxy", PROXY]
        if valid_cookies:
            cmd += ["--cookies", COOKIE_FILE]
        for kid, key in keys:
            cmd += ["--key", f"{kid}:{key}"]
        if subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0:
            for ext in (".mp4", ".mkv", ".webm"):
                p = DOWNLOAD_DIR / f"{safe}{ext}"
                if p.is_file() and p.stat().st_size > 0:
                    return str(p)

    if STREAM_ENGINE in ("auto", "ffmpeg") and ffmpeg:
        out_file = DOWNLOAD_DIR / f"{safe}.mp4"
        cmd = [ffmpeg, "-y"]
        if valid_cookies:
            try:
                hdr = Path(COOKIE_FILE).read_text(encoding="utf-8", errors="ignore").strip()
                if hdr:
                    cmd += ["-headers", f"Cookie: {hdr}"]
            except Exception:
                pass
        cmd += ["-i", url, "-c", "copy", str(out_file)]
        if subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0 and out_file.is_file():
            return str(out_file)

    return None


def find_ydl_file(ydl, info, outtmpl: str, is_audio: bool) -> str | None:
    for item in (info or {}).get("requested_downloads") or []:
        p = item.get("filepath") or item.get("_filename")
        if p and os.path.isfile(p):
            return p
    cand = (info or {}).get("_filename") or ydl.prepare_filename(info)
    if cand and os.path.isfile(cand):
        return cand
    stem = os.path.splitext(cand or outtmpl)[0]
    exts = (".mp3", ".m4a", ".opus", ".ogg") if is_audio else (".mp4", ".mkv", ".webm", ".mov")
    for ext in exts:
        if os.path.isfile(stem + ext):
            return stem + ext
    return None


@app.on_message(filters.private & filters.command("start"))
async def start_cmd(client, message):
    await message.reply_text("Send a video / .m3u8 / .mpd / Sun NXT link to download.\n/cancel - Cancel current task")


@app.on_message(filters.private & filters.command("cancel"))
async def cancel_cmd(client, message):
    CANCEL_REQUESTS.add(message.from_user.id)
    await message.reply_text("🛑 Cancellation requested.")


@app.on_message(filters.private & filters.text & ~filters.command(["start", "cancel"]))
async def handle_url(client, message):
    match = re.search(r"https?://[^\s]+", message.text or "")
    if not match:
        await message.reply_text("❌ Send a valid URL.")
        return

    url = match.group(0).rstrip(".,);]>")
    uid = message.from_user.id
    link_type = detect_link_type(url)
    status = await message.reply_text("⏳ Checking link...")

    title = "Video"
    note = ""

    if link_type == "sunnxt":
        meta = parse_sunnxt_url(url)
        title = meta["title"]
        note = f"Sun NXT (Show: {meta['show_id'] or 'N/A'} | Ep: {meta['content_id'] or 'N/A'}) | Cookies: {'Yes' if has_cookies() else 'No'}"
    elif link_type == "manifest":
        title = "Direct Stream (.m3u8 / .mpd)"
        note = f"DRM Keys: {'Yes' if parse_drm_keys() else 'No'} | Cookies: {'Yes' if has_cookies() else 'No'}"
    else:
        try:
            opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
            if PROXY:
                opts["proxy"] = PROXY
            if has_cookies():
                opts["cookiefile"] = COOKIE_FILE

            def probe():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(url, download=False)

            info = await asyncio.to_thread(probe)
            title = str((info or {}).get("title") or "Video")
        except Exception as exc:
            note = clean_text(exc, 250)

    USER_URLS[uid] = {"url": url, "title": title, "link_type": link_type}
    extra = f"\nℹ️ <i>{html.escape(note)}</i>" if note else ""
    await status.edit_text(
        f"🎬 <b>{html.escape(title)}</b>{extra}\n\nSelect quality or Audio MP3:",
        reply_markup=quality_keyboard(),
        parse_mode=ParseMode.HTML,
    )


@app.on_callback_query(filters.regex(r"^dl\|(?:\d+|mp3)$"))
async def handle_download_btn(client, callback: CallbackQuery):
    uid = callback.from_user.id
    data = USER_URLS.get(uid)
    if not data:
        await callback.answer("Send the link again.", show_alert=True)
        return

    choice = callback.data.split("|", 1)[1]
    is_audio = choice == "mp3"
    height = None if is_audio else int(choice)
    label = "Audio MP3" if is_audio else f"{height}p"

    await callback.answer(f"Starting {label}...")
    CANCEL_REQUESTS.discard(uid)
    status = await callback.message.reply_text(f"⏳ Downloading {label}...")

    out_file = None
    try:
        url = data["url"]
        title = sanitize_name(data["title"])
        link_type = data["link_type"]

        if link_type in ("sunnxt", "manifest") and not is_audio:
            out_file = await asyncio.to_thread(run_stream_download, url, f"{title}_{uid}", height)
            if not out_file:
                raise RuntimeError(
                    "Stream download failed. Sun NXT webpage URLs need a direct .m3u8/.mpd stream URL, "
                    "valid cookies.txt, and MANUAL_DRM_KEYS (if DRM-protected)."
                )
        else:
            outtmpl = str(DOWNLOAD_DIR / f"{title}_{uid}_%(id)s.%(ext)s")
            opts = {
                "outtmpl": outtmpl,
                "noplaylist": True,
                "nocolor": True,
                "progress_hooks": [make_progress_hook(client, status, uid, f"{title} ({label})")],
            }
            if PROXY:
                opts["proxy"] = PROXY
            if has_cookies():
                opts["cookiefile"] = COOKIE_FILE

            if is_audio:
                opts["format"] = "bestaudio/best"
                opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
            else:
                opts["format"] = f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"
                opts["merge_output_format"] = "mp4"

            def run_ydl():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    return find_ydl_file(ydl, info, outtmpl, is_audio)

            out_file = await asyncio.to_thread(run_ydl)

        if uid in CANCEL_REQUESTS:
            raise RuntimeError("Cancelled by user.")
        if not out_file or not os.path.isfile(out_file):
            raise RuntimeError("Output file not found.")

        await status.edit_text(f"📤 Uploading {label}...")
        if is_audio:
            await client.send_audio(chat_id=callback.message.chat.id, audio=out_file, title=title)
        else:
            await client.send_video(chat_id=callback.message.chat.id, video=out_file, supports_streaming=True)

        await status.delete()
    except Exception as exc:
        await status.edit_text(f"❌ Failed:\n<code>{clean_text(exc)}</code>", parse_mode=ParseMode.HTML)
    finally:
        CANCEL_REQUESTS.discard(uid)
        if out_file and os.path.isfile(out_file):
            try:
                os.remove(out_file)
            except OSError:
                pass


if __name__ == "__main__":
    print("🤖 Downloader bot running...")
    app.run()
