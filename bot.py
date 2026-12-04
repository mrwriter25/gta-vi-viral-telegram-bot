import asyncio
import html
import logging
import os
import re
import subprocess
import tempfile
import zipfile
import random
import urllib.error
import urllib.request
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
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
SOURCE_URLS = [x.strip() for x in re.split(r"[,;\n]+", os.getenv("GTA_SOURCE_URLS", "")) if x.strip()]
CLIP = Path(os.getenv("VIDEO_CLIP_PATH", "assets/clip.mp4"))
ROCKSTAR_CLIPS_ZIP = "https://media.rockstargames.com/VI/downloads/videos/GTAVI_Videos.zip"
GAMEPLAY_KEYWORDS = ("gameplay", "game-play", "trailer", "extended", "launch", "out now", "out_now", "pre-load")
ROCKSTAR_CACHE = Path("assets/rockstar_clips")
VIDEO_URLS = [x.strip() for x in re.split(r"[,;\n]+", os.getenv("GTA_VIDEO_URLS", "")) if x.strip()]
DIRECT_VIDEO_URLS = [x.strip() for x in re.split(r"[,;\n]+", os.getenv("GTA_DIRECT_VIDEO_URLS", "")) if x.strip()]
ADMIN_IDS = {int(x.strip()) for x in re.split(r"[,;\n]+", os.getenv("TELEGRAM_ADMIN_IDS", "")) if x.strip().isdigit()}
# This path must point to a GTA VI track that the channel is licensed to use.
MUSIC = Path(os.getenv("GTA_VI_MUSIC_PATH", os.getenv("MUSIC_PATH", "assets/music.mp3")))
# Mixkit "Games Music" by Grigoriy Nuzhny; see the Mixkit Free Stock Music License.
MIXKIT_MUSIC_URL = os.getenv("MIXKIT_MUSIC_URL", "https://assets.mixkit.co/music/706/706.mp3").strip()

def ensure_background_music():
    """Use a local licensed track, otherwise fetch and validate the configured Mixkit track."""
    temp_path = MUSIC.with_suffix(MUSIC.suffix + ".download")
    if MUSIC.is_file() and MUSIC.stat().st_size > 100_000:
        return True
    try:
        if not MIXKIT_MUSIC_URL.startswith("https://assets.mixkit.co/"):
            raise RuntimeError("MIXKIT_MUSIC_URL must be an HTTPS Mixkit asset URL")
        MUSIC.parent.mkdir(parents=True, exist_ok=True)
        request = urllib.request.Request(MIXKIT_MUSIC_URL, headers={"User-Agent": "GtaViNewsBot/1.0", "Accept": "audio/mpeg,*/*;q=0.5"})
        total = 0
        with urllib.request.urlopen(request, timeout=20) as response, temp_path.open("wb") as target:
            content_type = response.headers.get("Content-Type", "").lower()
            while True:
                block = response.read(256 * 1024)
                if not block:
                    break
                total += len(block)
                if total > 15_000_000:
                    raise RuntimeError("Music file exceeds 15 MB")
                target.write(block)
        if total < 100_000 or temp_path.read_bytes()[:512].lower().lstrip().startswith(b"<html"):
            raise RuntimeError(f"Mixkit did not return valid audio ({content_type}, {total} bytes)")
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(temp_path)], capture_output=True, text=True, timeout=8)
        if probe.returncode != 0 or "audio" not in (probe.stdout or "").lower():
            raise RuntimeError("Downloaded Mixkit file contains no readable audio stream")
        temp_path.replace(MUSIC)
        logging.info("Downloaded and validated Mixkit music (%s bytes)", total)
        return True
    except Exception as exc:
        logging.error("Could not prepare background music: %s", str(exc)[:300])
        temp_path.unlink(missing_ok=True)
        return False

FALLBACK_FEEDS = [
    # GTA VI-focused feed: links to original reporting and distinguishes verified facts.
    "https://gta6.how/news/rss.xml",
    # Established games press feeds for independent reporting.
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

async def fetch_youtube_sources():
    """Fetch recent public GTA VI video metadata using YouTube Data API v3."""
    if not YOUTUBE_API_KEY:
        return [], ["YOUTUBE_API_KEY saknas"]
    endpoint = "https://www.googleapis.com/youtube/v3/search"
    params = {
        "part": "snippet", "q": "GTA VI", "type": "video",
        "order": "date", "maxResults": 5, "regionCode": "SE",
        "relevanceLanguage": "en", "key": YOUTUBE_API_KEY,
    }
    timeout = aiohttp.ClientTimeout(total=9, connect=4)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(endpoint, params=params) as response:
                payload = await response.json(content_type=None)
                if response.status != 200:
                    error = payload.get("error", {}).get("message", f"HTTP {response.status}")
                    logging.warning("YouTube Data API request failed: HTTP %s: %s", response.status, error[:250])
                    return [], [f"YouTube API: {error[:180]}"]
        articles = []
        gta_pattern = re.compile(r"gta\s*(?:6|vi)|grand theft auto\s*(?:6|vi)", re.I)
        for item in payload.get("items", []):
            snippet = item.get("snippet", {})
            video_id = item.get("id", {}).get("videoId")
            title = clean_text(snippet.get("title", ""))
            description = clean_text(snippet.get("description", ""))
            if not video_id or not gta_pattern.search(title + " " + description):
                continue
            channel = clean_text(snippet.get("channelTitle", "YouTube"))
            published = snippet.get("publishedAt", "")
            articles.append({
                "title": title,
                "description": (f"Video från kanalen {channel}. Publicerad: {published}. " + description)[:1800],
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "feed": f"YouTube: {channel}",
            })
        return articles, []
    except Exception as exc:
        logging.warning("YouTube Data API error (%s)", type(exc).__name__)
        return [], [f"YouTube API: {type(exc).__name__}"]

async def fetch_sources():
    # Fetch RSS feeds and YouTube metadata at the same time to reduce waiting.
    urls = list(dict.fromkeys(SOURCE_URLS + FALLBACK_FEEDS))[:8]
    timeout = aiohttp.ClientTimeout(total=9, connect=4)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; GTA-VI-FactShortBot/1.0)", "Accept": "application/rss+xml, application/atom+xml, application/xml, */*"}
    async def fetch_rss():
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
            return await asyncio.gather(*(fetch_one(url) for url in urls))
    batches, (yt_articles, yt_errors) = await asyncio.gather(fetch_rss(), fetch_youtube_sources())
    results = [article for batch, _ in batches for article in batch] + yt_articles
    errors = [error for _, batch_errors in batches for error in batch_errors] + yt_errors
    unique, seen = [], set()
    for article in results:
        key = article["url"] or article["title"]
        if key not in seen:
            seen.add(key)
            unique.append(article)
    return unique[:5], errors

async def make_script(articles):
    if not articles:
        raise RuntimeError("Inga GTA VI-källor hittades.")
    material = "\n\n".join(
        f"KÄLLA {i+1}\nRubrik: {a['title']}\nUtdrag: {a['description'][:1400]}\nURL: {a['url']}"
        for i, a in enumerate(articles[:5])
    )
    if OPENAI_KEY:
        try:
            from openai import AsyncOpenAI
            client = AsyncOpenAI(api_key=OPENAI_KEY, timeout=25.0, max_retries=0)
            response = await client.responses.create(
                model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
                input=[
                    {"role": "system", "content": (
                        "Du är huvudmanusförfattare för en professionell svensk TikTok-kanal om Grand Theft Auto VI. "
                        "Skriv ENDAST berättarrösten, på naturlig och energisk svenska, cirka 30–38 ord (12–16 sekunder). "
                        "Struktur: 1) omedelbar hook som skapar nyfikenhet, 2) en tydlig huvudpoäng, "
                        "3) konkret detalj om spelet, Jason, Lucia, Vice City eller Leonida, "
                        "4) avsluta med en kort fråga som lockar kommentarer. "
                        "Välj EN huvudvinkel per video och undvik att rada upp fakta. Skriv som en människa som berättar, "
                        "med korta meningar, tydlig rytm och hög retention. "
                        "Använd bara påståenden som stöds av källutdragen eller tydligt etablerad officiell spelinformation. "
                        "Hitta aldrig på uppdrag, system, val, slut, dialog, scener eller karaktärsdetaljer. "
                        "Påstå inte att ett 'criminal profile'-system, ankle-monitor-system eller en viss förgrenad final finns "
                        "om källorna inte uttryckligen bekräftar det. Skilj fakta från spekulation. "
                        "Inga rubriker, tidskoder, punktlistor, emojis, hashtags, källhänvisningar eller bildinstruktioner. "
                        "Returnera endast texten som ska läsas upp."
                    )},
                    {"role": "user", "content": (
                        "Skapa ett nytt TikTok-manus. Välj den mest intressanta och bäst belagda vinkeln. "
                        "Variera mellan spelvärlden, Jason, Lucia, deras relation, aktiviteter och verifierade val/scenarier. "
                        "Om materialet inte stödjer en specifik mekanik, utelämna den.\n\n" + material
                    )},
                ],
            )
            script = response.output_text.strip()
            if script:
                return script
        except Exception:
            logging.exception("OpenAI script generation failed; use source-derived fallback")
    first = articles[0]
    title = first["title"].strip()
    excerpt = re.sub(r"https?://\\S+", "", first["description"].strip())[:220]
    if excerpt:
        return f"Det här kan förändra hur du ser på GTA VI. {title}. {excerpt} Vad tycker du om det här?"
    return f"Det händer nytt kring GTA VI. {title}. Vad vill du helst se mer av i spelet?"

def allowed_video_url(url):
    """Allow known video platforms or explicit HTTPS media-file URLs."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host:
            return False
        platform = (host == "youtu.be" or host.endswith(".youtube.com")
                    or host == "youtube.com" or host == "tiktok.com"
                    or host.endswith(".tiktok.com"))
        direct_file = parsed.scheme == "https" and parsed.path.lower().endswith(
            (".mp4", ".m4v", ".mov", ".webm"))
        return platform or direct_file
    except Exception:
        return False

def verify_video_file(path):
    """Reject HTML/error downloads and files without a readable video stream."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size < 100_000:
        return False
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=8,
        )
        return probe.returncode == 0 and "video" in (probe.stdout or "").lower()
    except Exception:
        return False

def download_direct_video(url, workdir):
    """Download a public HTTPS video file with a size cap and ffprobe validation."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.path.lower().endswith(
        (".mp4", ".m4v", ".mov", ".webm")
    ):
        return None
    target = Path(workdir) / "direct_source.mp4"
    request = urllib.request.Request(url, headers={
        "User-Agent": "GtaViNewsBot/1.0",
        "Accept": "video/*,application/octet-stream;q=0.8",
    })
    try:
        with urllib.request.urlopen(request, timeout=15) as response, target.open("wb") as out:
            if "text/html" in response.headers.get("Content-Type", "").lower():
                raise RuntimeError("Source returned HTML, not a video")
            total = 0
            while True:
                block = response.read(256 * 1024)
                if not block:
                    break
                total += len(block)
                if total > 90_000_000:
                    raise RuntimeError("Direct source exceeds 90 MB")
                out.write(block)
        if verify_video_file(target):
            logging.info("Direct video verified from %s", parsed.netloc)
            return target
        target.unlink(missing_ok=True)
        logging.warning("Direct video failed ffprobe validation: %s", parsed.netloc)
    except Exception as exc:
        target.unlink(missing_ok=True)
        logging.warning("Direct video source failed %s: %s", parsed.netloc, str(exc)[:160])
    return None

def get_rockstar_clip_cache():
    """Cache short GTA VI shots through GTA Town's public no-key MCP endpoint."""
    import json
    import urllib.request

    ROCKSTAR_CACHE.mkdir(parents=True, exist_ok=True)
    cached = [p for p in ROCKSTAR_CACHE.glob("*.mp4")
              if p.is_file() and p.stat().st_size > 100_000]
    if len(cached) >= 5:
        logging.info("GTA footage cache already has %s MP4 clips", len(cached))
        return cached

    endpoint = "https://gtatown.com/mcp"
    session_id = None
    rpc_id = 0

    def parse_response(raw, content_type):
        if "text/event-stream" in (content_type or "").lower():
            events = [line[6:].strip() for line in raw.decode("utf-8", "replace").splitlines()
                      if line.startswith("data:") and line[6:].strip()]
            for event in reversed(events):
                try:
                    return json.loads(event)
                except json.JSONDecodeError:
                    pass
            raise RuntimeError("MCP event stream did not contain JSON")
        return json.loads(raw.decode("utf-8", "replace"))

    def post(payload):
        nonlocal session_id
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "User-Agent": "GtaViNewsBot/1.0"}
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        request = urllib.request.Request(endpoint, data=json.dumps(payload).encode(),
                                        headers=headers)
        with urllib.request.urlopen(request, timeout=20) as response:
            session_id = response.headers.get("Mcp-Session-Id", session_id)
            raw = response.read()
            if not raw:
                return {}
            return parse_response(raw, response.headers.get("Content-Type", ""))

    def tool_call(name, args):
        nonlocal rpc_id
        rpc_id += 1
        result = post({"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
                       "params": {"name": name, "arguments": args}})
        if result.get("error"):
            raise RuntimeError(f"MCP {name}: {result['error']}")
        return result.get("result", {})

    try:
        rpc_id = 1
        init = post({"jsonrpc": "2.0", "id": rpc_id, "method": "initialize",
                     "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                               "clientInfo": {"name": "GtaViNewsBot", "version": "1.0"}}})
        if init.get("error"):
            raise RuntimeError(str(init["error"]))
        post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        rpc_id = 2
        listing = post({"jsonrpc": "2.0", "id": rpc_id, "method": "tools/list", "params": {}})
        tool_list = listing.get("result", {}).get("tools", [])
        search_tool = next((t for t in tool_list if t.get("name") == "search_footage"), None)
        clip_tool = next((t for t in tool_list if t.get("name") == "get_clip"), None)
        if not search_tool or not clip_tool:
            raise RuntimeError("GTA Town MCP search_footage/get_clip tools not found")

        def arguments_for(tool, wanted):
            props = tool.get("inputSchema", {}).get("properties", {})
            args = {k: v for k, v in wanted.items() if k in props}
            for key, spec in props.items():
                if key not in args and spec.get("type") == "string" and any(
                    term in key.lower() for term in ("query", "search", "text")
                ):
                    args[key] = wanted.get("query", "GTA VI trailer cars Vice City")
                    break
            for key, spec in props.items():
                if key not in args and spec.get("type") == "integer" and any(
                    term in key.lower() for term in ("limit", "count")
                ):
                    args[key] = 8
            return args

        search = tool_call("search_footage", arguments_for(
            search_tool, {"query": "GTA VI Rockstar official Trailer 2 car driving"}))
        logging.info("GTA Town footage search payload: %s", json.dumps(search, ensure_ascii=False)[:2400])
        shot_ids = []
        direct_clip_urls = {}
        def find_ids(obj):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    if key.lower() in ("shot_id", "shotid", "clip_id", "clipid", "id") and isinstance(value, str):
                        if re.fullmatch(r"[A-Za-z0-9_-]{3,60}", value):
                            shot_ids.append(value)
                    find_ids(value)
            elif isinstance(obj, list):
                for value in obj:
                    find_ids(value)
            elif isinstance(obj, str):
                try:
                    find_ids(json.loads(obj))
                except Exception:
                    # GTA Town returns structured tool output as human-readable text.
                    # Parse IDs and direct MP4 links independently; do not require
                    # the word "Rockstar Games" on the same line as the link.
                    for line in obj.splitlines():
                        ids_on_line = re.findall(r"\(([a-z]{1,3}\d{0,3}-\d{2,4})\)", line, re.I)
                        shot_ids.extend(ids_on_line)
                        mp4_match = re.search(r"MP4:\s*(https?://[^\s<>]+)", line, re.I)
                        if mp4_match:
                            url = mp4_match.group(1).rstrip(".,)")
                            if ids_on_line:
                                direct_clip_urls[ids_on_line[0]] = url
                    # Fallback across line breaks / markdown variants.
                    for match in re.finditer(r"\(([a-z]{1,3}\d{0,3}-\d{2,4})\).*?MP4:\s*(https?://[^\s<>]+)", obj, re.I | re.S):
                        direct_clip_urls[match.group(1)] = match.group(2).rstrip(".,)")
        # Broaden the search to multiple official trailer topics.
        search_queries = [
            "GTA VI Rockstar official Vice City neon night driving cars",
            "GTA VI Jason Duval official trailer character scenes",
            "GTA VI Lucia Caminos official trailer character scenes",
            "GTA VI police chase action vehicles official Rockstar trailer",
            "GTA VI Leonida Keys boats beaches swamp airboat official trailer",
            "GTA VI Port Gellhorn streets shops daytime official trailer",
            "GTA VI launch trailer coast aircraft sunset scenery",
            "GTA VI extended look Rockstar crowds wildlife street scenes",
        ]
        for query in search_queries:
            try:
                search = tool_call("search_footage", arguments_for(search_tool, {"query": query}))
                find_ids(search)
                logging.info("GTA Town footage query completed: %s", query)
            except Exception as search_error:
                logging.warning("GTA Town query skipped: %s", str(search_error)[:180])
        shot_ids = list(dict.fromkeys(shot_ids))
        logging.info("GTA Town multi-search returned %s unique shot IDs", len(shot_ids))

        def get_url(obj):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    if key.lower() in ("url", "download_url", "file_url", "video_url", "mp4_url", "href") and isinstance(value, str) and value.startswith("http"):
                        return value
                for value in obj.values():
                    result = get_url(value)
                    if result:
                        return result
            elif isinstance(obj, list):
                for value in obj:
                    result = get_url(value)
                    if result:
                        return result
            elif isinstance(obj, str):
                try:
                    return get_url(json.loads(obj))
                except Exception:
                    match = re.search(r'https?://[^\s<>"]+', obj)
                    return match.group(0).rstrip(".,)") if match else None
            return None

        for shot_id in shot_ids[:24]:
            wanted = {"shot_id": shot_id, "id": shot_id, "clip_id": shot_id,
                      "aspect_ratio": "9:16", "ratio": "9:16"}
            args = arguments_for(clip_tool, wanted)
            required = clip_tool.get("inputSchema", {}).get("required", [])
            for key in required:
                if key not in args and any(x in key.lower() for x in ("shot", "clip", "id")):
                    args[key] = shot_id
            try:
                clip_url = direct_clip_urls.get(shot_id)
                if not clip_url:
                    clip = tool_call("get_clip", args)
                    clip_url = get_url(clip)
                if not clip_url:
                    logging.warning("get_clip gave no direct file URL for %s", shot_id)
                    continue
                filename = "gtatown_" + re.sub(r"[^A-Za-z0-9_-]", "_", shot_id) + ".mp4"
                target = ROCKSTAR_CACHE / filename
                request = urllib.request.Request(
                    clip_url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (compatible; GtaViNewsBot/1.0)",
                        "Accept": "video/mp4,video/*;q=0.9,*/*;q=0.5",
                        "Referer": "https://gtatown.com/creators/footage",
                    },
                )
                # CDN rate limits are normal for a public community footage API.
                # Respect Retry-After, retry briefly, then stop this warm-up rather
                # than hammering the host or leaving a corrupt partial MP4.
                for attempt in range(3):
                    try:
                        with urllib.request.urlopen(request, timeout=30) as response, target.open("wb") as out:
                            total = 0
                            while True:
                                block = response.read(512 * 1024)
                                if not block:
                                    break
                                total += len(block)
                                if total > 80_000_000:
                                    raise RuntimeError("GTA Town clip exceeds 80 MB limit")
                                out.write(block)
                        break
                    except urllib.error.HTTPError as http_error:
                        target.unlink(missing_ok=True)
                        if http_error.code != 429:
                            raise
                        retry_after = http_error.headers.get("Retry-After", "")
                        try:
                            wait_seconds = min(8, max(1, int(retry_after)))
                        except (TypeError, ValueError):
                            wait_seconds = min(6, 2 ** attempt)
                        logging.warning("GTA Town CDN rate-limited this bot (429); retry %s/3 after %ss",
                                        attempt + 1, wait_seconds)
                        if attempt == 2:
                            logging.warning("Stopping footage cache warm-up after repeated HTTP 429")
                            return cached
                        import time
                        time.sleep(wait_seconds)
                if target.is_file() and target.stat().st_size > 100_000:
                    logging.info("Cached GTA Town shot=%s bytes=%s", shot_id, target.stat().st_size)
                    cached.append(target)
                    if len(cached) >= 5:
                        break
                else:
                    target.unlink(missing_ok=True)
            except Exception as cache_error:
                target.unlink(missing_ok=True)
                logging.warning("Could not cache GTA Town shot %s (%s): %s",
                                shot_id, type(cache_error).__name__, str(cache_error)[:220])
        if not cached:
            logging.warning("No downloadable MP4s returned by GTA Town footage API")
    except Exception as exc:
        logging.exception("GTA Town cache error (%s): %s", type(exc).__name__, str(exc)[:500])
    return cached

def download_source_clip(urls, workdir):
    """Prefer verified GTA VI footage cached from the public footage catalogue."""
    ROCKSTAR_CACHE.mkdir(parents=True, exist_ok=True)
    official = [p for p in ROCKSTAR_CACHE.glob("*.mp4")
                if p.is_file() and p.stat().st_size > 100_000 and verify_video_file(p)]
    if not official:
        # The previous code defined the GTA Town cache downloader but never called it.
        # Warm the cache here, before falling back to user-configured URLs.
        try:
            logging.info("GTA VI footage cache empty; fetching verified clips from GTA Town")
            official = get_rockstar_clip_cache()
            official = [p for p in official
                        if p.is_file() and p.stat().st_size > 100_000 and verify_video_file(p)]
        except Exception as cache_error:
            logging.warning("GTA VI footage cache fetch failed: %s", str(cache_error)[:240])
    if official:
        picked = random.choice(official)
        logging.info("Using verified cached GTA VI footage: %s (%s clips available)",
                     picked.name, len(official))
        return picked, "https://gtatown.com/creators/footage"
    combined_urls = list(dict.fromkeys(DIRECT_VIDEO_URLS + urls))
    random.shuffle(combined_urls)
    for url in combined_urls[:6]:
        if not allowed_video_url(url):
            logging.warning("Skipping unsupported video URL host")
            continue
        if urlparse(url).path.lower().endswith((".mp4", ".m4v", ".mov", ".webm")):
            direct = download_direct_video(url, workdir)
            if direct:
                return direct, url
            continue
        template = str(Path(workdir) / "source.%(ext)s")
        command = [
            "python", "-m", "yt_dlp", "--playlist-end", "1", "--no-warnings",
            "--socket-timeout", "4", "--retries", "0", "--fragment-retries", "0", "--extractor-retries", "0",
            "--max-filesize", "350M", "--format", "bv*[height<=720][ext=mp4]/b[height<=720][ext=mp4]/bv*[height<=720]+ba/b[height<=720]",
            "--download-sections", "*00:00:08-00:00:20", "--force-keyframes-at-cuts",
            "--merge-output-format", "mp4", "--remux-video", "mp4",
            "-o", template, url,
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=14)
            candidates = [p for p in Path(workdir).glob("source.*")
                          if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
            if result.returncode == 0 and candidates:
                candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
                valid = next((p for p in candidates if verify_video_file(p)), None)
                if valid:
                    logging.info("Downloaded and verified video source host=%s", urlparse(url).netloc)
                    return valid, url
            diagnostic = (result.stderr or "") + "\n" + (result.stdout or "")
            if "Sign in to confirm" in diagnostic or "not a bot" in diagnostic.lower():
                logging.warning("This video host requires verification; skipping URL and trying the next configured source.")
                continue
            logging.warning("Video download failed for host=%s: %s",
                           urlparse(url).netloc, diagnostic[-600:])
        except subprocess.TimeoutExpired:
            logging.warning("Video download timed out for host=%s", urlparse(url).netloc)
        except Exception:
            logging.exception("Video downloader error")
    logging.error("No verified gameplay clip could be downloaded from configured sources")
    return None, None

def generate_voiceover(script, voice_path):
    """Generate Swedish narration using the configured OpenAI API key."""
    if not OPENAI_KEY:
        return False
    try:
        from openai import OpenAI
        client = OpenAI(api_key=OPENAI_KEY, timeout=35.0, max_retries=0)
        speech = client.audio.speech.create(
            model=os.getenv("OPENAI_TTS_MODEL", "gpt-4o-mini-tts"),
            voice=os.getenv("OPENAI_TTS_VOICE", "onyx"),
            input=script,
            instructions="Speak fluent Swedish. Sound like an energetic, confident gaming creator. Natural pacing, clear pronunciation, expressive but not shouting. Do not add words."
        )
        speech.stream_to_file(str(voice_path))
        return voice_path.is_file() and voice_path.stat().st_size > 1000
    except Exception:
        logging.exception("Voiceover generation failed; render will use music only")
        return False

def media_duration(path):
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=8
        )
        return max(8.0, min(16.0, float(probe.stdout.strip()))) if probe.returncode == 0 else 15.0
    except Exception:
        return 22.0

def render_video(script, outpath, clip_path=None, voice_path=None):
    """Create a cinematic, music-led GTA VI fan edit: fast cuts, no captions or narration."""
    duration = 16.0
    selected_clip = Path(clip_path) if clip_path else CLIP
    if not selected_clip.is_file():
        raise RuntimeError("Inget riktigt GTA VI-gameplayklipp tillgängligt.")

    # Build a short montage from distinct, already-verified cached GTA VI clips.
    candidates = [
        p for p in ROCKSTAR_CACHE.glob("*.mp4")
        if p.is_file() and p.stat().st_size > 100_000
        and p.resolve() != selected_clip.resolve() and verify_video_file(p)
    ]
    random.shuffle(candidates)
    montage = [selected_clip] + candidates[:5]
    segment_duration = duration / len(montage)

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-filter_threads", "1", "-filter_complex_threads", "1", "-threads", "1"]
    for clip in montage:
        cmd += ["-stream_loop", "-1", "-i", str(clip)]

    music_exists = ensure_background_music()
    if not music_exists:
        raise RuntimeError(
            "Kunde inte hämta bakgrundsmusiken. Kontrollera Mixkit-URL eller GTA_VI_MUSIC_PATH."
        )
    cmd += ["-stream_loop", "-1", "-i", str(MUSIC)]

    filters = []
    video_labels = []
    for idx, clip in enumerate(montage):
        label = f"v{idx}"
        filters.append(
            f"[{idx}:v]trim=duration={segment_duration:.3f},setpts=PTS-STARTPTS,"
            "fps=24,scale=720:1280:force_original_aspect_ratio=increase:flags=fast_bilinear,"
            "crop=720:1280,setsar=1,eq=saturation=1.16:contrast=1.07:brightness=0.01,"
            f"unsharp=3:3:0.35[{label}]"
        )
        video_labels.append(f"[{label}]")
    filters.append("".join(video_labels) + f"concat=n={len(montage)}:v=1:a=0[vout]")

    music_idx = len(montage)
    fade_start = max(0.0, duration - 0.8)
    filters.append(
        f"[{music_idx}:a]volume=0.72,afade=t=in:st=0:d=0.35,"
        f"afade=t=out:st={fade_start:.2f}:d=0.8,alimiter=limit=0.95[aout]"
    )

    cmd += ["-filter_complex", ";".join(filters), "-map", "[vout]", "-map", "[aout]",
            "-t", f"{duration:.3f}", "-r", "24", "-c:v", "libx264",
            "-threads", "2", "-preset", "ultrafast", "-crf", "23",
            "-maxrate", "4500k", "-bufsize", "9000k", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-shortest",
            "-movflags", "+faststart", str(outpath)]
    logging.info(
        "GTA VI cinematic edit: 720x1280 24fps, %s quick-cut clips, music-led, no captions/voice",
        len(montage)
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=85)
    except subprocess.TimeoutExpired:
        logging.exception("Cinematic GTA VI edit exceeded 85 seconds")
        raise RuntimeError("Videoredigeringen tog för lång tid på Render. Prova igen.")
    if proc.returncode:
        logging.error("ffmpeg failed: %s", proc.stderr[-2500:])
        raise RuntimeError("FFmpeg kunde inte skapa GTA VI-editen. Se Render-loggen.")

@router.message(Command("start"))
async def start(message: Message):
    await message.answer("🎮 GTA VI Shorts Studio\n\n/make — skapa ett faktabaserat short\n/status — botstatus\n/sources — visa nyhetskällor\n/clips — videokällor\n/id — visa ditt Telegram-ID\n\nMP4 skickas till dig för granskning. Publicering sker manuellt.")

@router.message(Command("id"))
async def show_id(message: Message):
    await message.answer(
        f"Telegram chat/user ID: {message.from_user.id if message.from_user else message.chat.id}\n"
        "För att låsa boten till dig: lägg ID:t i Render Environment som "
        "TELEGRAM_ADMIN_IDS. Flera ID separeras med kommatecken."
    )

@router.message(Command("status"))
async def status(message: Message):
    ROCKSTAR_CACHE.mkdir(parents=True, exist_ok=True)
    clips = [p for p in ROCKSTAR_CACHE.glob("*.mp4") if p.is_file() and p.stat().st_size > 100_000]
    cache_mb = sum(p.stat().st_size for p in clips) / (1024 * 1024)
    video_sources = len([u for u in VIDEO_URLS + DIRECT_VIDEO_URLS if allowed_video_url(u)])
    await message.answer(
        "🛠 GTA VI Bot status\n"
        f"Videoklipp i cache: {len(clips)} ({cache_mb:.1f} MB)\n"
        f"Manus/nyhetskällor konfigurerade: {len(SOURCE_URLS)}\n"
        f"YouTube Data API: {'aktiv' if YOUTUBE_API_KEY else 'saknar nyckel'}\n"
        f"Externa videolänkar: {video_sources}\n"
        f"Videojobb pågår: {'ja' if MAKE_LOCK.locked() else 'nej'}\n"
        f"Admin-ID låsta: {'ja' if ADMIN_IDS else 'nej — konfigurera TELEGRAM_ADMIN_IDS'}\n"
        "Publicering: manuell granskning, ingen automatisk publicering."
    )

@router.message(Command("sources"))
async def sources(message: Message):
    configured = SOURCE_URLS or ["(GTA_SOURCE_URLS saknas; reservflöden används)"]
    await message.answer("Källor:\n" + "\n".join(configured) + "\n\nInbyggda reservflöden:\n" + "\n".join(FALLBACK_FEEDS))


@router.message(Command("clips"))
async def clips(message: Message):
    if not VIDEO_URLS and not DIRECT_VIDEO_URLS:
        await message.answer(
            "Boten söker automatiskt i GTA Towns trailerbibliotek.\n"
            "Valfritt: lägg till GTA_VIDEO_URLS (YouTube/TikTok) eller GTA_DIRECT_VIDEO_URLS (direkta HTTPS MP4/MOV/WebM)."
        )
        return
    all_urls = VIDEO_URLS + DIRECT_VIDEO_URLS
    hosts = [urlparse(u).netloc for u in all_urls if allowed_video_url(u)]
    await message.answer("Videokällor (" + str(len(hosts)) + "):\n" + "\n".join(u for u in all_urls if allowed_video_url(u))[:3500] +
                         "\n\nBotten försöker hämta första tillgängliga källan vid /make. Kontrollera alltid licens och kreditering.")

@router.message(Command("make"))
async def make(message: Message):
    if ADMIN_IDS and (not message.from_user or message.from_user.id not in ADMIN_IDS):
        await message.answer("Den här boten är privat. Kontakta botens ägare.")
        return
    if MAKE_LOCK.locked():
        await message.answer("En video håller redan på att skapas. Vänta tills den är klar och försök igen.")
        return
    async with MAKE_LOCK:
        await _make_job(message)

async def safe_status_edit(message, text, attempts=4):
    """Telegram status updates are best-effort; never let a brief network reset kill rendering."""
    for attempt in range(attempts):
        try:
            await message.edit_text(text)
            return True
        except Exception as exc:
            if attempt == attempts - 1:
                logging.warning("Telegram status update failed after %s attempts: %s", attempts, str(exc)[:240])
                return False
            delay = min(2 ** attempt, 8)
            logging.warning("Telegram status update failed (attempt %s/%s); retrying in %ss: %s",
                            attempt + 1, attempts, delay, str(exc)[:180])
            await asyncio.sleep(delay)
    return False


async def safe_status_delete(message):
    try:
        await message.delete()
    except Exception as exc:
        logging.warning("Could not delete Telegram status message: %s", str(exc)[:180])


async def _make_job(message: Message):
    status = await message.answer("⏳ /make startat — hämtar nyhetskällor…")
    phase = "RSS"
    try:
        logging.info("/make started chat_id=%s", message.chat.id)
        articles, errors = await asyncio.wait_for(fetch_sources(), timeout=12)
        logging.info("/make RSS finished articles=%s errors=%s", len(articles), len(errors))
        if not articles:
            detail = "\n".join(errors[:4]) or "Inga matchande GTA VI-artiklar hittades just nu."
            await safe_status_edit(status, "Kunde inte hitta källmaterial.\n\n" + detail[:2200])
            return

        phase = "manus"
        await safe_status_edit(status, "📰 Källor hittade. Skriver ett kort faktamanus…")
        script = await asyncio.wait_for(make_script(articles), timeout=22)
        logging.info("/make script finished chars=%s", len(script))

        phase = "videokälla"
        await safe_status_edit(status, "🎮 Manus klart. Hämtar officiellt gameplay-klipp…")
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "gta_vi_short.mp4"
            clip, clip_url = await asyncio.wait_for(
                asyncio.to_thread(download_source_clip, VIDEO_URLS, td),
                timeout=38,
            )
            if clip is None:
                raise RuntimeError("Videokällorna svarade inte inom tidsgränsen eller blockerade Render. Lägg till en fungerande offentlig gameplay-videolänk i Render → Environment → GTA_VIDEO_URLS (högst två länkar testas per /make). Ingen bakgrundsvideo skickas.")

            phase = "render"
            await safe_status_edit(status, "🎬 Skapar cinematic GTA VI-edit med snabba klipp och musik…")
            await asyncio.wait_for(
                asyncio.to_thread(render_video, script, output, clip, None),
                timeout=100,
            )
            if not output.is_file() or output.stat().st_size < 100_000:
                raise RuntimeError("Videofilen blev tom eller för liten efter renderingen.")
            logging.info("/make render finished size=%s", output.stat().st_size)

            phase = "upload"
            await safe_status_edit(status, "📤 Videon är klar. Skickar den till Telegram…")
            # Send only the video: no source list, description, or credit block in Telegram.
            await asyncio.wait_for(
                message.answer_video(FSInputFile(output)),
                timeout=90,
            )
        await safe_status_delete(status)
        logging.info("/make completed successfully")
    except asyncio.TimeoutError:
        logging.exception("/make timeout at phase=%s", phase)
        await safe_status_edit(status, 
            f"⏱️ /make tog för lång tid i steget: {phase}.\n"
            "Försök igen. Jag har lagt in timeout så boten inte ska fastna utan svar."
        )
    except Exception as exc:
        logging.exception("/make failed at phase=%s", phase)
        try:
            await safe_status_edit(status, f"❌ /make misslyckades i steget {phase}: {str(exc)[:1200]}")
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
