# GTA VI Viral Shorts Telegram Bot

Creates a sourced short-video draft and sends the MP4 to your Telegram for review.

## Setup
1. Create a Telegram bot with **@BotFather** and copy its token.
2. Install FFmpeg locally, or run with Docker.
3. Copy `.env.example` to `.env`; add your token and (optional) OpenAI API key.
4. Put footage you own or have permission to use at `assets/clip.mp4`.
5. Put licensed/royalty-free music at `assets/music.mp3` (optional).
6. Install: `pip install -r requirements.txt`
7. Start: `python bot.py`
8. Open your bot and send `/make`.

## Docker
`docker build -t gta-vi-shorts-bot .`
`docker run --env-file .env -v "$PWD/assets:/app/assets" gta-vi-shorts-bot`

## Important
- The bot drafts and sends videos; upload/publishing is manual and reviewable.
- Scraped source pages may not be clean RSS/article feeds. For reliability, configure official article URLs or build a dedicated RSS parser.
- Never use leaked/pre-release footage. Use your own gameplay, licensed clips, or visuals you have permission to publish.
- Rockstar's public fan-content guidance generally describes non-commercial use; commercial use of GTA footage may need rights-holder permission. See Rockstar support.
- Use music you have licensed or music available under the destination platform's permitted library. A song being in GTA does not mean you can reuse it.
- YouTube monetization requires original value, commentary, and meaningful editing; mass-produced/reused clips can be ineligible.
- No bot can guarantee views or income. Treat this as a testable content business, not guaranteed passive income.
