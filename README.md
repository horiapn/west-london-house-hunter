# West London House Hunter (24/7)

Automated West London rental-hunting assistant for a 4-person house share (4–5 bed whole houses, late-February 2027 move-in).

## What It Does
1. **Watches your dedicated alert inbox (IMAP)** every 60s for instant alerts from Rightmove, Zoopla, OpenRent, and OnTheMarket (handles multi-listing digests, deduplicates across agencies, catches price drops, and gracefully gates blocked OpenRent/Zoopla emails).
2. **Enriches each property** with `postcodes.io` borough council tax, OpenStreetMap road/rail noise & nearest gym, real pedestrian walk-time to the nearest major Tube/Overground hub, and live **TfL Journey Planner** info commute (Imperial).
3. **Runs Gemini Vision AI** across the listing text, floorplan, and photos for natural light (overall + ensuite), true separate living room, kitchen/appliances, bedroom sizes, a grounded Honest Take, and *"Ask the Agent"* questions.
4. **Scores out of 100 (100% shared-house fair)** with **Biggest Point Losses** context, **Suggested Fair Room Split**, and hard gates (no sharers, room-only shares, March 8+ move-in, budget caps).
5. **Logs everything to Google Sheets** and pings your **Telegram group** for 75+ matches with inline voting (`👍 / 👎 / ❓`). Once ≥2/4 tap `👍`, it prepares/sends a tailored enquiry email and drops the agent's phone number.
6. **1-Click Browser Capture (`browser_extension/`):** Send any OpenRent or Zoopla listing you already have open in Chrome or iPhone Safari straight to `/ingest` for the full Vision + scoring pipeline.

## Local Quickstart (Mac)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Fill in your keys in .env, then run tests:
pytest -v
```

### CLI Commands (Safe to Run Anytime Alongside Railway)
```bash
.venv/bin/python -m src.cli check "https://www.rightmove.co.uk/properties/..."
.venv/bin/python -m src.cli scan "https://www.rightmove.co.uk/property-to-rent/find.html?..." 20
```

## Deploy 24/7 on Railway
1. Connect your private GitHub repo in Railway (**New Project → Deploy from GitHub repo**).
2. Paste your `.env` values into Railway's **Variables** tab (`Dockerfile` & `railway.toml` handle build and `/health` automatically).
