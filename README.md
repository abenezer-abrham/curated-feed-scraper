# Curated Blog & News Feed Scraper

A lightweight Python scraper that collects **text-only blogs and interesting news** (cybersecurity incidents, infrastructure shutdowns, Ethiopia/East Africa news, OSINT & engineering blogs) from free RSS, Atom, and HTML sources while strictly **filtering out videos**.

## Features
- **100% Free Sources Out of the Box**: Pre-configured with independent security blogs (`Krebs on Security`, `BleepingComputer`, `The Hacker News`, `Schneier on Security`, `DataBreaches.net`, `The Register`), investigative OSINT (`Bellingcat`), Ethiopian news (`Addis Standard`, `Borkena`, `BirrMetrics`), tech aggregators (`Hacker News`, `Lobsters`, `Rest of World`), and dynamic Google News RSS topic searches.
- **Strict No-Video Filter**: Automatically rejects YouTube, Vimeo, TikTok, Twitch, Rumble, Reels, `.mp4`/`.webm` links, `[Video]` titles, and video-embed-only posts.
- **Optional Google Gemini Integration (Free Tier)**: Set `GEMINI_API_KEY` and pass `--use-gemini` (and optionally `--discover`) to let Gemini rank, tag, summarize, and discover extra free text sources. Without a key, it cleanly falls back to local keyword & depth scoring.
- **Deduplication & Multi-Format Output**: Tracks seen URLs in SQLite (`data/feed_cache.db`) and writes `output/curated_feed.md`, `output/curated_feed.html`, and `output/curated_feed.json`.

## Setup

```bash
pip install -r requirements.txt
```

## Cloud Hosting (Runs 24/7 Off Your PC)

You can host this completely off your PC using either option:

### Option A: 100% Free 24/7 GitHub Actions + GitHub Pages (No Server Needed)
1. Push this folder to a GitHub repository.
2. In GitHub **Settings → Pages**, set **Source** to **GitHub Actions**.
3. (Optional) Add `GEMINI_API_KEY` in **Settings → Secrets and variables → Actions** and/or a remote `SOURCES_URL` variable pointing to a raw JSON URL so you can edit sources remotely.
4. GitHub Actions ([.github/workflows/scrape.yml](.github/workflows/scrape.yml)) scrapes every 30 minutes 24/7, writes `docs/feed.json`, and publishes the WSJ-style reader (`docs/index.html`) to your GitHub Pages URL. Clicking **Refresh Feed** fetches the latest `feed.json` from GitHub Pages CDN.

### Option B: Cloud Container (Google Cloud Run / Render / Railway / Fly.io)
A production `Dockerfile` is included. The server automatically binds `0.0.0.0:$PORT`, stores runtime cache in `DATA_DIR` (`/tmp/curated-data`), supports remote `SOURCES_URL`, and refreshes automatically on cold starts (`ensure_fresh_if_stale`):
```bash
# Example Google Cloud Run deploy (after `gcloud auth login` and selecting a project):
gcloud run deploy curated-dispatch --source . --allow-unauthenticated --region europe-west1
```

## Usage

### 1. Local 24/7 Live Web Reader (Optional)
Start the continuous 24/7 scraper + live web dashboard at `http://127.0.0.1:8787`:
```bash
./run_24_7.sh
# or customize interval (minutes) and Gemini mode:
python3 server.py --port 8787 --interval 15 --scrape-on-start
```
Features in the browser UI:
- Scrapes automatically every 15 minutes 24/7 and archives all non-video articles into SQLite (`data/feed_cache.db`).
- **Refresh Feed** button triggers an immediate live scrape and updates the page.
- Category tabs (`All Stories`, `Cybersecurity`, `Ethiopia & Africa`, `Investigative`, `Tech & Blogs`), instant search, and Paper/Dark theme toggle.

To keep it running permanently in the background across reboots on Linux (`systemd --user`):
```bash
./install_service.sh
```

### 2. One-Shot CLI Mode
Run with heuristic curation (zero API keys needed):
```bash
python3 main.py --limit 20
```

Focus on a specific topic (creates an extra dynamic Google News RSS search and boosts matching stories):
```bash
python3 main.py --topic "Ethiopia cyberattack OR Federal Police OR government shutdown" --fetch-bodies
```

Enable optional Gemini curation & source discovery:
```bash
export GEMINI_API_KEY="your-free-google-ai-studio-key"
python3 main.py --topic "cyberattack government shutdown ethiopia" --use-gemini --discover --fetch-bodies
```

## Run Tests

```bash
python3 -m unittest discover -s tests -v
```
