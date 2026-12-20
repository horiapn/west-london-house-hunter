from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Tuple
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class StationHub:
    name: str
    lat: float
    lon: float
    lines: Tuple[str, ...]
    hub_quality: float  # 1.0 = top multi-line hub, 0.85-0.95 = strong secondary station
    area_badge: str     # Human-readable hub badge for Telegram card (not a penalty!)


# Major West London Tube / Overground / Elizabeth line stations across the target corridor.
# Your 4 primary hubs (Shepherd's Bush, Hammersmith, West Brompton, Ealing Broadway) + Earl's Court get 1.00;
# other good corridor stations get 0.84-0.96 so close walks there still report accurately & score well.
TARGET_HUBS: Tuple[StationHub, ...] = (
    # Core 4 goated hubs + Earl's Court
    StationHub("Shepherd's Bush", 51.5046, -0.2187, ("Central", "Mildmay Overground"), 1.00, "Shepherd's Bush"),
    StationHub("Hammersmith", 51.4926, -0.2239, ("District", "Piccadilly", "H&C", "Circle"), 1.00, "Hammersmith"),
    StationHub("West Brompton", 51.4872, -0.1955, ("District", "Mildmay Overground"), 1.00, "West Brompton"),
    StationHub("Ealing Broadway", 51.5152, -0.3017, ("Elizabeth", "Central", "District", "GWR"), 1.00, "Ealing Broadway"),
    StationHub("Earl's Court", 51.4920, -0.1934, ("District", "Piccadilly"), 1.00, "Earl's Court"),
    # Strong adjacent multi-line / Imperial-adjacent hubs
    StationHub("South Kensington", 51.4941, -0.1738, ("District", "Circle", "Piccadilly"), 0.98, "South Kensington"),
    StationHub("Gloucester Road", 51.4945, -0.1829, ("District", "Circle", "Piccadilly"), 0.96, "Gloucester Road"),
    StationHub("Barons Court", 51.4905, -0.2139, ("District", "Piccadilly"), 0.94, "Barons Court / Hammersmith"),
    StationHub("Turnham Green", 51.4951, -0.2547, ("District", "Piccadilly"), 0.94, "Turnham Green / Chiswick"),
    StationHub("Gunnersbury", 51.4915, -0.2754, ("District", "Mildmay Overground"), 0.92, "Gunnersbury / Chiswick"),
    StationHub("Acton Town", 51.5028, -0.2801, ("District", "Piccadilly"), 0.92, "Acton / Ealing"),
    StationHub("Ealing Common", 51.5101, -0.2882, ("District", "Piccadilly"), 0.92, "Ealing Common"),
    StationHub("Holland Park", 51.5072, -0.2056, ("Central",), 0.92, "Holland Park / Shepherd's Bush"),
    StationHub("White City", 51.5120, -0.2240, ("Central",), 0.90, "White City / Shepherd's Bush"),
    StationHub("Wood Lane", 51.5097, -0.2244, ("H&C", "Circle"), 0.88, "White City / Shepherd's Bush"),
    StationHub("Acton Main Line", 51.5170, -0.2676, ("Elizabeth",), 0.90, "Acton / Ealing"),
    # Solid corridor stations inside the 1-mile search circles
    StationHub("West Kensington", 51.4907, -0.2065, ("District",), 0.88, "West Kensington"),
    StationHub("Ravenscourt Park", 51.4942, -0.2359, ("District",), 0.88, "Ravenscourt Park"),
    StationHub("Fulham Broadway", 51.4804, -0.1950, ("District",), 0.88, "Fulham / West Brompton"),
    StationHub("Parsons Green", 51.4753, -0.2011, ("District",), 0.88, "Parsons Green / Fulham"),
    StationHub("Stamford Brook", 51.4950, -0.2459, ("District",), 0.86, "Stamford Brook / Chiswick"),
    StationHub("Chiswick Park", 51.4946, -0.2678, ("District",), 0.86, "Chiswick Park"),
    StationHub("Goldhawk Road", 51.5018, -0.2267, ("H&C", "Circle"), 0.86, "Shepherd's Bush / Brackenbury"),
    StationHub("Shepherd's Bush Market", 51.5058, -0.2265, ("H&C", "Circle"), 0.86, "Shepherd's Bush"),
    StationHub("Kensington (Olympia)", 51.4983, -0.2106, ("Mildmay Overground", "District"), 0.86, "Olympia / Brook Green"),
    StationHub("Putney Bridge", 51.4682, -0.2089, ("District",), 0.84, "Putney Bridge / Fulham"),
    StationHub("Latimer Road", 51.5136, -0.2174, ("H&C", "Circle"), 0.84, "North Kensington / W10"),
    StationHub("East Acton", 51.5168, -0.2474, ("Central",), 0.84, "East Acton"),
    StationHub("South Ealing", 51.5011, -0.3072, ("Piccadilly",), 0.84, "South Ealing"),
    StationHub("Northfields", 51.4995, -0.3142, ("Piccadilly",), 0.84, "Northfields / Ealing"),
    StationHub("West Ealing", 51.5137, -0.3204, ("Elizabeth",), 0.86, "West Ealing"),
    StationHub("Kew Gardens", 51.4771, -0.2850, ("District", "Mildmay Overground"), 0.86, "Kew Gardens / Chiswick"),
)

# Verified coordinates (via postcodes.io) for live TfL journey planner (info-only, not scored)
DESTINATIONS: Dict[str, Tuple[float, float, str]] = {
    "imperial": (51.4993, -0.1792, "0900"),      # Imperial College London (SW7 2AZ)
}

# Approximate monthly Band E council tax (full 100% rate — 2 students + 2 non-students)
# Used when a listing doesn't specify exact council tax.
BOROUGH_MONTHLY_COUNCIL_TAX: Dict[str, int] = {
    "Hammersmith and Fulham": 165,
    "Wandsworth": 115,
    "Westminster": 120,
    "Kensington and Chelsea": 185,
    "Ealing": 235,
    "Hounslow": 225,
    "Brent": 240,
    "Richmond upon Thames": 250,
}
DEFAULT_MONTHLY_COUNCIL_TAX = 210

# Monthly utility estimates (gas, electricity, water, fibre broadband)
ESTIMATED_MONTHLY_UTILITIES: Dict[int, int] = {
    4: 350,
    5: 420,
}

# Amortised monthly furnishing adjustment for unfurnished houses (~£900 upfront / 12m)
UNFURNISHED_MONTHLY_ADJUSTMENT = 75

# Bills-included total monthly budget bands (ideal_max, hard_max)
# (+£200 negotiation grace band in scoring.py before hard reject)
BUDGET_INCL_BILLS: Dict[int, Tuple[int, int]] = {
    4: (4350, 4600),  # Ideal <= £4,350 (1250+1100+1000+1000), gem stretch £4,600, hard reject > £4,800
    5: (5350, 5650),  # Ideal <= £5,350 (1250+1100+3*1000), gem stretch £5,650, hard reject > £5,850
}

# Proven quiet, leafy West London residential postcode sectors (checked only when NOT on a loud main road/rail)
QUIET_POCKET_SECTORS: Dict[str, str] = {
    "W14 0": "Brook Green",
    "W14 9": "Barons Court / West Kensington",
    "W6 0": "Brackenbury / Ravenscourt Park",
    "W6 7": "Brook Green / Brackenbury",
    "W6 9": "Hammersmith Riverside / Ravenscourt",
    "W4 1": "Chiswick / Turnham Green",
    "W4 2": "Chiswick / Bedford Park",
    "W4 3": "Chiswick / Turnham Green",
    "W4 4": "Chiswick / Gunnersbury",
    "W4 5": "Chiswick / Gunnersbury",
    "W5 2": "Haven Green / Ealing Broadway",
    "W5 3": "Ealing Common",
    "W5 5": "Ealing Green / Walpole",
    "W12 9": "Askew / Wendell Park",
    "SW6 4": "Parsons Green",
    "SW6 5": "Fulham / Parsons Green",
    "SW10 9": "West Brompton",
}

# Known desirable quiet residential pockets (address fallback)
QUIET_POCKET_KEYWORDS: Tuple[str, ...] = (
    "brook green",
    "brackenbury",
    "ravenscourt",
    "barons court",
    "stamford brook",
    "chiswick",
    "turnham green",
    "gunnersbury",
    "holland park",
    "askew",
    "wendell park",
    "ealing green",
    "haven green",
    "pitshanger",
    "brompton",
    "parsons green",
    "walham green",
)

# Known noisy arterial corridors (extra flag alongside OSM road check)
NOISY_ROAD_KEYWORDS: Tuple[str, ...] = (
    "uxbridge road",
    "talgarth road",
    "westway",
    "hammersmith broadway",
    "great west road",
    "chiswick high road",
    "earl's court road",
    "earls court road",
    "north end road",
    "shepherd's bush green",
    "shepherds bush green",
    "goldhawk road",
    "king street",
    "lillie road",
    "cromwell road",
)


@dataclass
class Settings:
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", "").strip())
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip())
    tfl_app_key: str = field(default_factory=lambda: os.getenv("TFL_APP_KEY", "").strip())

    gmail_address: str = field(default_factory=lambda: os.getenv("GMAIL_ADDRESS", "").strip())
    gmail_app_password: str = field(default_factory=lambda: os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip())
    imap_poll_seconds: int = field(default_factory=lambda: int(os.getenv("IMAP_POLL_SECONDS", "60")))
    outreach_auto_send: bool = field(default_factory=lambda: os.getenv("OUTREACH_AUTO_SEND", "false").lower() == "true")
    housemate_cc_emails: List[str] = field(
        default_factory=lambda: [
            e.strip() for e in os.getenv("HOUSEMATE_CC_EMAILS", "").split(",") if e.strip()
        ]
    )

    google_sheet_id: str = field(default_factory=lambda: os.getenv("GOOGLE_SHEET_ID", "").strip())
    google_service_account_json: str = field(default_factory=lambda: os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip())
    google_service_account_file: str = field(default_factory=lambda: os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json").strip())
    google_sheets_webhook_url: str = field(default_factory=lambda: os.getenv("GOOGLE_SHEETS_WEBHOOK_URL", "").strip())
    google_sheets_webhook_secret: str = field(default_factory=lambda: os.getenv("GOOGLE_SHEETS_WEBHOOK_SECRET", "").strip())

    group_intro_name: str = field(default_factory=lambda: os.getenv("GROUP_INTRO_NAME", "Horia & housemates").strip())
    group_tenant_profile: str = field(
        default_factory=lambda: os.getenv(
            "GROUP_TENANT_PROFILE",
            "Four tidy, reliable tenants (two Imperial College postgraduate students and two young professionals) "
            "currently living in Chiswick W4, looking for a long-term 12+ month tenancy.",
        ).strip()
    )
    target_move_in_date: date = field(
        default_factory=lambda: date.fromisoformat(os.getenv("TARGET_MOVE_IN_DATE", "2027-02-22"))
    )
    move_out_deadline: date = field(
        default_factory=lambda: date.fromisoformat(os.getenv("MOVE_OUT_DEADLINE", "2027-02-28"))
    )
    move_in_grace_days: int = field(default_factory=lambda: int(os.getenv("MOVE_IN_GRACE_DAYS", "7")))

    instant_alert_threshold: int = field(default_factory=lambda: int(os.getenv("INSTANT_ALERT_THRESHOLD", "75")))
    digest_threshold: int = field(default_factory=lambda: int(os.getenv("DIGEST_THRESHOLD", "60")))
    vote_approval_threshold: int = field(default_factory=lambda: int(os.getenv("VOTE_APPROVAL_THRESHOLD", "2")))
    max_photos_for_vision: int = field(default_factory=lambda: int(os.getenv("MAX_PHOTOS_FOR_VISION", "40")))
    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "data/house_hunter.db").strip())
    digest_hour_utc: int = field(default_factory=lambda: int(os.getenv("DIGEST_HOUR_UTC", "20")))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8080")))
    ingest_secret: str = field(default_factory=lambda: os.getenv("INGEST_SECRET", "").strip())


def load_settings() -> Settings:
    return Settings()
