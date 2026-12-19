# West London House Hunter (24/7)

Automated West London rental-hunting assistant for a 4-person house share (4–5 bed houses, late-February 2027 move-in).

## What It Does
1. **Watches your dedicated alert inbox (IMAP)** every 60s for instant alerts from Rightmove, Zoopla, OpenRent, and OnTheMarket (and deduplicates across agencies + catches price drops).
2. **Enriches each property** with `postcodes.io` borough council tax, OpenStreetMap road/rail noise & nearest gym, real pedestrian walk-time to the nearest major Tube/Overground hub, and live **TfL Journey Planner** commutes (Imperial, Bushey, KO Muay Thai, Los Banditos).
3. **Runs Gemini Vision AI** across the listing text, floorplan, and photos for natural light (overall + ensuite), true separate living room, kitchen/appliances, bedroom fairness, an honest 2–3 sentence take, and *"Ask the Agent"* questions.
4. **Scores out of 100** (with hard gates for no-sharers, post-Feb-28 availability, and budget caps).
5. **Logs everything to Google Sheets** and pings your **Telegram group** for 75+ matches with inline voting (`👍 / 👎 / ❓`). Once ≥2/4 tap `👍`, it drafts/sends a tailored enquiry email and drops the agent's phone number to call immediately.

## Local Quickstart (Mac)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Fill in your keys in .env, then run:
python -m src.main
```

### Test a Single Listing URL From Terminal
```bash
python -m src.cli check "https://www.rightmove.co.uk/properties/..."
```

### Run Tests
```bash
pytest -v
```

## Deploy 24/7 on Railway
1. Push this folder to a private GitHub repo.
2. In Railway: **New Project → Deploy from GitHub repo** (uses `Dockerfile` and `railway.toml` automatically).
3. Paste your `.env` values into Railway's **Variables** tab and deploy.
