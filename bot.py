import os, asyncio, logging, tempfile, subprocess, re
from pathlib import Path
from urllib.parse import urlparse
import aiohttp
from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import Message, FSInputFile
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY", "")
SOURCE_URLS = [u.strip() for u in os.getenv("GTA_SOURCE_URLS", "").split(",") if u.strip()]
CLIP = Path(os.getenv("VIDEO_CLIP_PATH", "assets/clip.mp4"))
MUSIC = Path(os.getenv("MUSIC_PATH", "assets/music.mp3"))
router = Router()

async def fetch_sources():
    """Fetch configured official/credible pages. Keep source URLs in the generated caption."""
    chunks = []
    timeout = aiohttp.ClientTimeout(total=18)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent":"GTA-VI-FanNewsBot/1.0"}) as session:
        for url in SOURCE_URLS[:5]:
            try:
                async with session.get(url) as r:
                    if r.status != 200: continue
                    html = await r.text()
                    # Lightweight HTML-to-text extraction; keep it conservative.
                    html = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
                    text = re.sub(r"(?s)<[^>]+>", " ", html)
                    text = re.sub(r"&nbsp;|&#39;|&quot;|&amp;", " ", text)
                    text = re.sub(r"\\s+", " ", text).strip()
                    if text: chunks.append(f"SOURCE: {url}\\nCONTENT: {text[:4500]}")
            except Exception as e:
                logging.warning("Source fetch failed %s: %s", url, e)
    return chunks

async def make_script(source_text):
    if not OPENAI_KEY:
        # Safe fallback: don't invent facts; make a sourced explainer prompt from fetched text.
        return ("GTA VI-uppdatering: här är vad källan faktiskt säger. "
                "Kolla källänken i beskrivningen och skilj bekräftade uppgifter från rykten. "
                "Skriv gärna vad du vill att vi granskar härnäst.")
    from openai import AsyncOpenAI
    client = AsyncOpenAI(api_key=OPENAI_KEY)
    response = await client.responses.create(
        model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
        input=[
            {"role":"system","content":
             "Skriv ett svenskt, originellt 25-35 sekunders GTA VI nyhets-/faktascript. "
             "Använd ENDAST verifierbara fakta i källtexten. Om uppgift saknas, säg det. "
             "Inga leaks, inga påhittade rykten, inga falska påståenden. "
             "Leverera en kort hook och 4-6 meningar, lätt att läsa som voiceover."},
            {"role":"user","content":"Källmaterial:\n"+source_text}
        ]
    )
    return response.output_text.strip()

def render_video(script, outpath):
    if not CLIP.exists():
        raise RuntimeError("Lägg in en egen/licensierad vertikal gameplay- eller bakgrundsklippfil i assets/clip.mp4.")
    # Split into subtitle cards by sentence; text file escaped for FFmpeg subtitles.
    sentences = re.split(r'(?<=[.!?])\s+', script)
    sentences = [s.strip() for s in sentences if s.strip()][:7]
    duration = max(18, min(38, len(sentences)*4.5))
    with tempfile.TemporaryDirectory() as td:
        srt = Path(td)/"captions.srt"
        def stamp(t):
            h=int(t//3600); m=int((t%3600)//60); sec=t%60
            return f"{h:02}:{m:02}:{sec:06.3f}".replace(".",",")
        with srt.open("w", encoding="utf-8") as f:
            for i, sentence in enumerate(sentences):
                start=i*duration/max(1,len(sentences)); end=(i+1)*duration/max(1,len(sentences))
                sentence=sentence.replace("--","—")
                f.write(f"{i+1}\\n{stamp(start)} --> {stamp(end)}\\n{sentence}\\n\\n")
        srt_path=str(srt).replace("\\\\","/").replace(":","\\\\:")
        cmd=["ffmpeg","-y","-stream_loop","-1","-i",str(CLIP)]
        if MUSIC.exists(): cmd += ["-stream_loop","-1","-i",str(MUSIC)]
        vf=f"scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,subtitles='{srt_path}':force_style='FontName=Arial,FontSize=18,Outline=3,Shadow=1,Alignment=2,MarginV=170'"
        cmd += ["-t",str(duration),"-vf",vf,"-c:v","libx264","-preset","veryfast","-crf","23","-pix_fmt","yuv420p"]
        if MUSIC.exists():
            cmd += ["-map","0:v:0","-map","1:a:0","-af","volume=0.16","-c:a","aac","-shortest"]
        else: cmd += ["-an"]
        cmd += [str(outpath)]
        subprocess.run(cmd, check=True, capture_output=True, text=True)

@router.message(Command("start"))
async def start(m: Message):
    await m.answer(
        "🎮 GTA VI Shorts Studio\n\n"
        "/make — skapa ett faktabaserat short\n"
        "/sources — visa konfigurerade källor\n\n"
        "Botten skickar en färdig MP4 till dig för granskning. "
        "Publicering är manuell i första versionen."
    )

@router.message(Command("sources"))
async def sources(m: Message):
    await m.answer("Källor:\n" + ("\n".join(SOURCE_URLS) if SOURCE_URLS else
                                  "Inga källor inställda ännu. Lägg till GTA_SOURCE_URLS i .env"))

@router.message(Command("make"))
async def make(m: Message):
    await m.answer("🔎 Hämtar källmaterial och bygger klippet…")
    source_chunks = await fetch_sources()
    if not source_chunks:
        await m.answer("Kunde inte läsa källorna. Kontrollera GTA_SOURCE_URLS och försök igen.")
        return
    script = await make_script("\n\n".join(source_chunks))
    await m.answer("📝 Manus:\n\n"+script[:3500])
    try:
        with tempfile.TemporaryDirectory() as td:
            out=Path(td)/"gta_vi_short.mp4"
            await asyncio.to_thread(render_video, script, out)
            await m.answer_video(FSInputFile(out), caption="GTA VI fact short • Granska fakta och rättigheter före publicering.")
    except Exception as e:
        logging.exception("Render error")
        await m.answer(f"Videorendering misslyckades: {e}")

async def main():
    if not TOKEN: raise RuntimeError("Sätt TELEGRAM_BOT_TOKEN i .env")
    bot=Bot(TOKEN); dp=Dispatcher(); dp.include_router(router)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
