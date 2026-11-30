import asyncio
import html
import logging
import os
import re
import subprocess
import tempfile
import zipfile
import random
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree

import aiohttp
from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import FSInputFile, Message
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
OPENAI_KEY = os.getenv("OPENAI_API_KEY", "").strip()
SOURCE_URLS = [x.strip() for x in re.split(r"[,;\n]+", os.getenv("GTA_SOURCE_URLS", "")) if x.strip()]
CLIP = Path(os.getenv("VIDEO_CLIP_PATH", "assets/clip.mp4"))
ROCKSTAR_CLIPS_ZIP = "https://media-rockstargames-com.akamaized.net/VI/downloads/videos/GTAVI_Videos.zip"
GAMEPLAY_KEYWORDS = ("gameplay", "trailer", "extended", "launch", "out now", "game play")
ROCKSTAR_CACHE = Path("assets/rockstar_clips")
VIDEO_URLS = [x.strip() for x in re.split(r"[,;\n]+", os.getenv("GTA_VIDEO_URLS", "")) if x.strip()]
MUSIC = Path(os.getenv("MUSIC_PATH", "assets/music.mp3"))
FALLBACK_FEEDS = [
    "https://www.gamespot.com/feeds/news/",
    "https://www.pcgamer.com/feeds.xml",
    "https://feeds.feedburner.com/ign/news",
    "https://feeds.feedburner.com/ign/games-all",
]
router = Router()
MAKE_LOCK = asyncio.Lock()

def clean_text(value):
    value = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value or "")
    value = re.sub(r"(?s)<[^>]+>", " ", value)
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()

def parse_feed(body, source_url):
    parsed = []
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return parsed
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1].lower() not in ("item", "entry"):
            continue
        title = desc = link = ""
        for child in list(node):
            tag = child.tag.rsplit("}", 1)[-1].lower()
            if tag == "title":
                title = clean_text("".join(child.itertext()))
            elif tag in ("description", "summary", "content", "encoded"):
                desc = clean_text("".join(child.itertext())) or desc
            elif tag == "link":
                link = child.attrib.get("href", "") or (child.text or "").strip()
        if not link:
            link = source_url
        if title:
            parsed.append({"title": title, "description": desc[:1800], "url": link, "feed": source_url})
    gta_pattern = re.compile(r"gta\s*(?:6|vi)|grand theft auto\s*(?:6|vi)", re.I)
    return [x for x in parsed if gta_pattern.search(x["title"] + " " + x["description"])][:6]

async def fetch_sources():
    # Fetch feeds concurrently with short per-feed timeouts; a slow RSS host
    # should not hold the whole video job hostage.
    urls = list(dict.fromkeys(SOURCE_URLS + FALLBACK_FEEDS))[:8]
    timeout = aiohttp.ClientTimeout(total=9, connect=4)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; GTA-VI-FactShortBot/1.0)", "Accept": "application/rss+xml, application/atom+xml, application/xml, */*"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async def fetch_one(url):
            p = urlparse(url)
            if p.scheme not in ("http", "https") or not p.netloc:
                return [], ["Ogiltig URL"]
            try:
                async with session.get(url, allow_redirects=True) as response:
                    if response.status != 200:
                        return [], [f"{p.netloc}: HTTP {response.status}"]
                    body = await response.text(errors="replace")
                    return parse_feed(body, str(response.url)), []
            except Exception as exc:
                logging.info("RSS source skipped (%s): %s", p.netloc, type(exc).__name__)
                return [], [f"{p.netloc}: {type(exc).__name__}"]
        batches = await asyncio.gather(*(fetch_one(url) for url in urls))
    results = [article for batch, _ in batches for article in batch]
    errors = [error for _, batch_errors in batches for error in batch_errors]
    unique, seen = [], set()
    for article in results:
        key = article["url"] or article["title"]
        if key not in seen:
            seen.add(key)
            unique.append(article)
    return unique[:5], errors

async def make_script(articles):
    if not articles:
        raise RuntimeError("RSS-källorna nådde fram men innehöll inga matchande GTA VI-artiklar.")
    material = "\n\n".join(f"Rubrik: {a['title']}\nUtdrag: {a['description']}\nURL: {a['url']}" for a in articles[:4])
    if OPENAI_KEY:
        try:
            from openai import AsyncOpenAI
            client = AsyncOpenAI(api_key=OPENAI_KEY, timeout=18.0, max_retries=0)
            response = await client.responses.create(
                model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
                input=[
                    {"role": "system", "content": "Skriv ett svenskt, cirka 25 sekunders faktamanus för en GTA VI short. Använd ENDAST fakta i källutdragen. Inga spekulationer eller påhitt. Om utdragen är tunna, säg det. Kort hook och högst fem meningar."},
                    {"role": "user", "content": material},
                ],
            )
            text = response.output_text.strip()
            if text:
                return text
        except Exception:
            logging.exception("OpenAI script generation failed; use source-derived fallback")
    first = articles[0]
    excerpt = first["description"].strip()
    if excerpt:
        return f"GTA VI – en ny uppdatering att granska.\n\nKällans rubrik är: {first['title']}.\n\nI utdraget står: {excerpt[:450]}.\n\nDet här är vad källan faktiskt uppger. Läs originalet innan du drar egna slutsatser."
    return f"GTA VI – en ny artikel har publicerats.\n\nRubriken från {urlparse(first['feed']).netloc} lyder: {first['title']}.\n\nVi har bara rubriken i flödet och lägger därför inte till fler detaljer. Öppna källan för hela sammanhanget."


def allowed_video_url(url):
    try:
        host = (urlparse(url).hostname or "").lower()
        return urlparse(url).scheme in ("http", "https") and (
            host == "youtu.be" or host.endswith(".youtube.com") or host == "youtube.com"
            or host == "tiktok.com" or host.endswith(".tiktok.com")
        )
    except Exception:
        return False

def get_rockstar_clip_cache():
    """Fetch Rockstar's public archive and cache all short character/cover clips."""
    ROCKSTAR_CACHE.mkdir(parents=True, exist_ok=True)
    # Ignore the old character-promo cache: it is not gameplay footage.
    cached = [p for p in ROCKSTAR_CACHE.glob("*.mp4")
              if any(k in p.name.lower() for k in GAMEPLAY_KEYWORDS)]
    if cached:
        return cached
    # Delete stale promo-only assets so the bot cannot randomly select them.
    for stale in ROCKSTAR_CACHE.glob("*.mp4"):
        if stale not in cached:
            stale.unlink(missing_ok=True)
    archive = ROCKSTAR_CACHE / 'official_clips.zip'
    try:
        import urllib.request
        req = urllib.request.Request(ROCKSTAR_CLIPS_ZIP, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=90) as response, archive.open('wb') as out:
            while True:
                block = response.read(1024 * 1024)
                if not block: break
                out.write(block)
        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
            # Only extract actual official gameplay/trailer-style video assets.
            # Character introductions and cover-art animations are deliberately excluded.
            for name in names:
                base = Path(name).name.lower()
                if not base.endswith(".mp4") or not any(k in base for k in GAMEPLAY_KEYWORDS):
                    continue
                info = zf.getinfo(name)
                # Avoid giant extended presentations on a 512-MB Render instance.
                if info.file_size > 350 * 1024 * 1024:
                    logging.info("Skipping oversized official video asset: %s (%s bytes)", base, info.file_size)
                    continue
                target = ROCKSTAR_CACHE / Path(name).name
                with zf.open(name) as src, target.open('wb') as dst:
                    while True:
                        block = src.read(1024 * 1024)
                        if not block: break
                        dst.write(block)
        archive.unlink(missing_ok=True)
    except Exception:
        logging.exception('Official Rockstar short-clip download failed')
        archive.unlink(missing_ok=True)
    gameplay = [p for p in ROCKSTAR_CACHE.glob("*.mp4")
                if any(k in p.name.lower() for k in GAMEPLAY_KEYWORDS)]
    logging.info("Official gameplay/trailer cache ready: %s eligible clips", len(gameplay))
    return gameplay

def download_source_clip(urls, workdir):
    """Use cached official clips first; otherwise try configured source URLs."""
    # Never download/extract a large media archive inside a user's /make request.
    # A background startup task fills this cache; generation uses only ready files.
    official = [p for p in ROCKSTAR_CACHE.glob("*.mp4")
                if any(k in p.name.lower() for k in GAMEPLAY_KEYWORDS)]
    if official:
        picked = random.choice(official)
        logging.info("Using cached official Rockstar clip: %s", picked.name)
        return picked, "https://www.rockstargames.com/VI/media/videos"
    for url in urls:
        if not allowed_video_url(url):
            logging.warning("Skipping unsupported video URL host")
            continue
        template = str(Path(workdir) / "source.%(ext)s")
        command = [
            "python", "-m", "yt_dlp", "--playlist-end", "1", "--no-warnings",
            "--socket-timeout", "8", "--retries", "0", "--fragment-retries", "0",
            "--max-filesize", "350M", "--format", "bv*[height<=720][ext=mp4]/b[height<=720][ext=mp4]/bv*[height<=720]+ba/b[height<=720]",
            "--download-sections", "*00:00:10-00:00:35", "--force-keyframes-at-cuts",
            "--merge-output-format", "mp4", "--remux-video", "mp4",
            "-o", template, url,
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=55)
            candidates = [p for p in Path(workdir).glob("source.*")
                          if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
            if result.returncode == 0 and candidates:
                candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
                if candidates[0].stat().st_size > 100_000:
                    logging.info("Downloaded video source host=%s", urlparse(url).netloc)
                    return candidates[0], url
            diagnostic = (result.stderr or "") + "\n" + (result.stdout or "")
            if "Sign in to confirm" in diagnostic or "not a bot" in diagnostic.lower():
                logging.warning("YouTube blocked automated download (login/cookie verification); stopping source attempts and using fallback video.")
                break
            logging.warning("Video download failed for host=%s: %s",
                           urlparse(url).netloc, diagnostic[-600:])
        except subprocess.TimeoutExpired:
            logging.warning("Video download timed out for host=%s", urlparse(url).netloc)
        except Exception:
            logging.exception("Video downloader error")
    logging.error("No verified gameplay clip could be downloaded from configured sources")
    return None, None

def render_video(script, outpath, clip_path=None):
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", script.replace("\n", " ")) if s.strip()][:7]
    if not sentences:
        sentences = [script[:200]]
    duration = max(10, min(14, len(sentences) * 2.0))
    with tempfile.TemporaryDirectory() as td:
        srt = Path(td) / "captions.srt"
        def stamp(t):
            h, rem = divmod(t, 3600)
            m, sec = divmod(rem, 60)
            return f"{int(h):02}:{int(m):02}:{sec:06.3f}".replace(".", ",")
        with srt.open("w", encoding="utf-8") as file:
            for i, sentence in enumerate(sentences):
                start = i * duration / len(sentences)
                end = (i + 1) * duration / len(sentences)
                sentence = sentence.replace("--", "—")
                file.write(f"{i+1}\n{stamp(start)} --> {stamp(end)}\n{sentence}\n\n")
        subtitle_path = str(srt).replace("\\", "/").replace(":", "\\:")
        # Never produce a fake graphic video: this pipeline requires real GTA footage.
        selected_clip = Path(clip_path) if clip_path else CLIP
        if not selected_clip.is_file():
            raise RuntimeError("Inget riktigt GTA VI-gameplayklipp tillgängligt. Kontrollera officiell klippcache eller GTA_VIDEO_URLS.")
        if selected_clip.is_file():
            inputs = ["-stream_loop", "-1", "-i", str(selected_clip)]
            video_filter = f"fps=10,scale=360:640:force_original_aspect_ratio=increase:flags=fast_bilinear,crop=360:640,subtitles='{subtitle_path}':force_style='FontName=DejaVu Sans,FontSize=14,Outline=2,Shadow=0,Alignment=2,MarginV=80'"
        else:
            raise RuntimeError("Vägrar rendera en bakgrundsbild utan gameplay. Ingen riktig GTA VI-video hittades.")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-filter_threads", "1", "-filter_complex_threads", "1", "-threads", "1", *inputs]
        music_exists = MUSIC.is_file()
        if music_exists:
            cmd += ["-stream_loop", "-1", "-i", str(MUSIC)]
        cmd += ["-t", str(duration), "-vf", video_filter, "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-crf", "28", "-maxrate", "1800k", "-bufsize", "3600k", "-pix_fmt", "yuv420p"]
        if music_exists:
            cmd += ["-map", "0:v:0", "-map", "1:a:0", "-af", "volume=0.15", "-c:a", "aac"]
        else:
            cmd += ["-an"]
        cmd += ["-movflags", "+faststart", str(outpath)]
        logging.info("FFmpeg started: 360x640, 10fps, short low-memory encode")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=55)
        except subprocess.TimeoutExpired:
            logging.warning("Source-footage encode exceeded 55s; switching to fast generated background fallback")
            fallback_filter = (
                "drawbox=x='mod(t*35,w)':y=0:w=90:h=960:color=0x6655ff@0.18:t=fill,"
                "drawbox=x='mod(t*22+120,w)':y='ih*0.18':w=45:h='ih*0.64':color=0x22aaff@0.12:t=fill,"
                f"subtitles='{subtitle_path}':force_style='FontName=DejaVu Sans,FontSize=14,Outline=2,Shadow=0,Alignment=2,MarginV=80'"
            )
            fallback_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-filter_threads", "1", "-threads", "1",
                "-f", "lavfi", "-i", f"color=c=0x101827:s=360x640:r=10:d={duration}",
                "-t", str(duration), "-vf", fallback_filter,
                "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast",
                "-crf", "32", "-maxrate", "550k", "-bufsize", "1100k",
                "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart", str(outpath)
            ]
            proc = subprocess.run(fallback_cmd, capture_output=True, text=True, timeout=35)
        if proc.returncode:
            logging.error("ffmpeg failed: %s", proc.stderr[-2500:])
            raise RuntimeError("FFmpeg misslyckades även med reservrenderingen. Se Render-loggen.")

@router.message(Command("start"))
async def start(message: Message):
    await message.answer("🎮 GTA VI Shorts Studio\n\n/make — skapa ett faktabaserat short\n/sources — visa källstatus\n\nMP4 skickas till dig för granskning. Publicering sker manuellt.")

@router.message(Command("sources"))
async def sources(message: Message):
    configured = SOURCE_URLS or ["(GTA_SOURCE_URLS saknas; reservflöden används)"]
    await message.answer("Källor:\n" + "\n".join(configured) + "\n\nInbyggda reservflöden:\n" + "\n".join(FALLBACK_FEEDS))


@router.message(Command("clips"))
async def clips(message: Message):
    if not VIDEO_URLS:
        await message.answer(
            "Inga videolänkar konfigurerade. Lägg till GTA_VIDEO_URLS i Render Environment.\n"
            "Använd endast offentliga klipp du har rätt att återanvända. Separera länkar med kommatecken."
        )
        return
    hosts = [urlparse(u).netloc for u in VIDEO_URLS if allowed_video_url(u)]
    await message.answer("Videokällor (" + str(len(hosts)) + "):\n" + "\n".join(u for u in VIDEO_URLS if allowed_video_url(u))[:3500] +
                         "\n\nBotten försöker hämta första tillgängliga källan vid /make. Kontrollera alltid licens och kreditering.")

@router.message(Command("make"))
async def make(message: Message):
    if MAKE_LOCK.locked():
        await message.answer("En video håller redan på att skapas. Vänta tills den är klar och försök igen.")
        return
    async with MAKE_LOCK:
        await _make_job(message)

async def _make_job(message: Message):
    status = await message.answer("⏳ /make startat — hämtar nyhetskällor…")
    phase = "RSS"
    try:
        logging.info("/make started chat_id=%s", message.chat.id)
        articles, errors = await asyncio.wait_for(fetch_sources(), timeout=12)
        logging.info("/make RSS finished articles=%s errors=%s", len(articles), len(errors))
        if not articles:
            detail = "\n".join(errors[:4]) or "Inga matchande GTA VI-artiklar hittades just nu."
            await status.edit_text("Kunde inte hitta källmaterial.\n\n" + detail[:2200])
            return

        phase = "manus"
        await status.edit_text("📰 Källor hittade. Skriver ett kort faktamanus…")
        script = await asyncio.wait_for(make_script(articles), timeout=22)
        logging.info("/make script finished chars=%s", len(script))

        phase = "videokälla"
        await status.edit_text("🎞️ Manus klart. Hämtar/ väljer videoklipp…")
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "gta_vi_short.mp4"
            clip, clip_url = await asyncio.wait_for(
                asyncio.to_thread(download_source_clip, VIDEO_URLS, td),
                timeout=15,
            )
            if clip is None:
                raise RuntimeError("Kunde inte hämta ett riktigt GTA VI-gameplayklipp från den officiella videocachen eller GTA_VIDEO_URLS. Ingen textbakgrund skickas.")

            phase = "render"
            await status.edit_text("⚡ Klippet är valt. Renderar MP4 med undertexter…")
            await asyncio.wait_for(
                asyncio.to_thread(render_video, script, output, clip),
                timeout=110,
            )
            if not output.is_file() or output.stat().st_size < 100_000:
                raise RuntimeError("Videofilen blev tom eller för liten efter renderingen.")
            logging.info("/make render finished size=%s", output.stat().st_size)

            phase = "upload"
            await status.edit_text("📤 Videon är klar. Skickar den till Telegram…")
            sources = "\n".join(f"• {a['title']}\n{a['url']}" for a in articles[:3])
            video_credit = ("\n\nGameplay-videokälla:\n" + clip_url) if clip_url else "\n\nGameplay-videokälla: Rockstar Games officiella mediaarkiv."
            caption = ("GTA VI Fact Short • Granska innan publicering.\n\nNyhetskällor:\n" + sources + video_credit)
            await asyncio.wait_for(
                message.answer_video(FSInputFile(output), caption=caption[:1024]),
                timeout=90,
            )
        await status.delete()
        logging.info("/make completed successfully")
    except asyncio.TimeoutError:
        logging.exception("/make timeout at phase=%s", phase)
        await status.edit_text(
            f"⏱️ /make tog för lång tid i steget: {phase}.\n"
            "Försök igen. Jag har lagt in timeout så boten inte ska fastna utan svar."
        )
    except Exception as exc:
        logging.exception("/make failed at phase=%s", phase)
        try:
            await status.edit_text(f"❌ /make misslyckades i steget {phase}: {str(exc)[:1200]}")
        except Exception:
            logging.exception("Could not update /make status message")

async def health(request):
    from aiohttp import web
    return web.json_response({"status": "ok", "bot": "GtaViNewsBot", "telegram_token_set": bool(TOKEN)})

async def main():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN saknas i Render Environment")
    from aiohttp import web

    bot = Bot(TOKEN)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000")))
    await site.start()
    logging.info("Render health endpoint listening on %s", os.getenv("PORT", "10000"))

    # Warm the official-footage cache asynchronously; /make never waits for this
    # large archive operation and immediately falls back if clips are not ready.
    asyncio.create_task(asyncio.to_thread(get_rockstar_clip_cache))

    # Keep the Telegram polling supervisor alive if polling unexpectedly exits.
    # Render may briefly overlap old/new instances during deploys, so conflicts
    # are logged and retried with backoff instead of crashing the container.
    retry_delay = 5
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        while True:
            try:
                logging.info("Starting Telegram polling supervisor")
                await dispatcher.start_polling(
                    bot,
                    polling_timeout=30,
                    close_bot_session=False,
                )
                logging.warning("Telegram polling stopped unexpectedly; retrying in %s seconds", retry_delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Telegram polling crashed; retrying in %s seconds", retry_delay)
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
    finally:
        await runner.cleanup()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
