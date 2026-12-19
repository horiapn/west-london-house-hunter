from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from .models import Listing, ProcessedListing


def compute_fingerprint(listing: Listing) -> str:
    """
    Cross-portal dedup fingerprint using outcode + street name (before first comma,
    numbers & street-type suffixes stripped) + bedrooms.
    Matches 'Sinclair Gardens, London W14' (W14 0AU), '12 Sinclair Gardens, W14' (W14),
    and 'Sinclair Gardens, Brook Green, London W14 0AU' while keeping different streets distinct.
    """
    pc_raw = (listing.postcode or "").strip().upper()
    m_out = re.match(r"^([A-Z]{1,2}\d[A-Z\d]?)", pc_raw)
    outcode = m_out.group(1) if m_out else ""
    if not outcode:
        m_addr_out = re.search(r"\b([A-Z]{1,2}\d[A-Z\d]?)\b", (listing.address or "").upper())
        outcode = m_addr_out.group(1) if m_addr_out else ""

    abbrev = {
        "rd": "road", "st": "street", "ave": "avenue", "gdns": "gardens",
        "cres": "crescent", "sq": "square", "pl": "place", "ter": "terrace",
        "ln": "lane", "cl": "close", "dr": "drive", "ct": "court",
    }

    street_key = ""
    for part in (listing.address or "").lower().split(","):
        part = part.replace("'", "").replace("\u2019", "")
        part = re.sub(r"\b(?:flat|apt|apartment|unit|house|room)\s*\d+[a-z]?\b", " ", part)
        part = re.sub(r"\b\d+[a-z]?\b", " ", part)
        tokens = [t for t in re.findall(r"[a-z]+", part) if t not in {"london", "uk"}]
        if tokens:
            # Expand suffix abbreviation only on the last token so "St Peters" keeps "st"
            if tokens[-1] in abbrev:
                tokens[-1] = abbrev[tokens[-1]]
            street_key = " ".join(tokens[:4])
            break

    if outcode and street_key:
        key_part = f"{outcode}|{street_key}"
    elif street_key:
        key_part = street_key
    elif outcode:
        key_part = outcode
    else:
        key_part = listing.url.lower().split("?")[0]
    raw = f"{key_part}|beds={listing.bedrooms or 0}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class Storage:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS listings (
                    fingerprint TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    portal TEXT NOT NULL,
                    external_id TEXT,
                    title TEXT,
                    address TEXT,
                    postcode TEXT,
                    monthly_rent INTEGER,
                    effective_cost INTEGER,
                    bedrooms INTEGER,
                    score INTEGER,
                    tier_action TEXT,
                    status TEXT DEFAULT 'new',
                    payload_json TEXT,
                    telegram_message_id INTEGER,
                    digest_sent INTEGER DEFAULT 0,
                    outreach_sent INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_urls (
                    url TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS votes (
                    fingerprint TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    vote TEXT NOT NULL, -- yes | no | info
                    voted_at TEXT NOT NULL,
                    PRIMARY KEY (fingerprint, user_id)
                );

                CREATE TABLE IF NOT EXISTS seen_emails (
                    message_uid TEXT PRIMARY KEY,
                    processed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS email_retries (
                    message_uid TEXT PRIMARY KEY,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    first_attempt_at TEXT NOT NULL,
                    next_retry_at TEXT NOT NULL
                );
                """
            )
            # Migrate older schema cleanly if first_attempt_at column is missing
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(email_retries)").fetchall()}
            if "first_attempt_at" not in cols:
                conn.execute("DROP TABLE email_retries")
                conn.execute(
                    """
                    CREATE TABLE email_retries (
                        message_uid TEXT PRIMARY KEY,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        first_attempt_at TEXT NOT NULL,
                        next_retry_at TEXT NOT NULL
                    )
                    """
                )

    def should_retry_email_now(self, message_uid: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT next_retry_at FROM email_retries WHERE message_uid = ?", (message_uid,)
            ).fetchone()
            if not row:
                return True
            return datetime.utcnow() >= datetime.fromisoformat(row["next_retry_at"])

    def record_email_retry(self, message_uid: str, max_hours: float = 6.0) -> Tuple[int, bool]:
        """
        Record a transient failure with exponential backoff (2m, 5m, 15m, 30m, 60m).
        Returns (attempts, expired) where expired=True once max_hours have elapsed.
        """
        now = datetime.utcnow()
        backoff_mins = (2, 5, 15, 30, 60)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT attempts, first_attempt_at FROM email_retries WHERE message_uid = ?",
                (message_uid,),
            ).fetchone()
            if row:
                attempts = int(row["attempts"]) + 1
                first_at = datetime.fromisoformat(row["first_attempt_at"])
            else:
                attempts = 1
                first_at = now
            delay = backoff_mins[min(attempts - 1, len(backoff_mins) - 1)]
            next_at = now + timedelta(minutes=delay)
            conn.execute(
                """
                INSERT INTO email_retries (message_uid, attempts, first_attempt_at, next_retry_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(message_uid) DO UPDATE SET
                    attempts = excluded.attempts,
                    next_retry_at = excluded.next_retry_at
                """,
                (message_uid, attempts, first_at.isoformat(), next_at.isoformat()),
            )
            expired = (now - first_at) >= timedelta(hours=max_hours)
            return attempts, expired

    def is_email_processed(self, message_uid: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_emails WHERE message_uid = ?", (message_uid,)
            ).fetchone()
            return row is not None

    def mark_email_processed(self, message_uid: str) -> None:
        now = datetime.utcnow().isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO seen_emails (message_uid, processed_at) VALUES (?, ?)",
                (message_uid, now),
            )

    def is_url_seen(self, url: str) -> bool:
        clean = url.split("?")[0].rstrip("/")
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM seen_urls WHERE url = ?", (clean,)).fetchone()
            return row is not None

    def get_existing_by_fingerprint(self, fingerprint: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM listings WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
            return dict(row) if row else None

    def save_processed_listing(self, item: ProcessedListing, payload_dict: Dict) -> None:
        now = datetime.utcnow().isoformat()
        clean_url = item.listing.url.split("?")[0].rstrip("/")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO listings (
                    fingerprint, url, portal, external_id, title, address, postcode,
                    monthly_rent, effective_cost, bedrooms, score, tier_action, status,
                    payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    url=excluded.url,
                    monthly_rent=excluded.monthly_rent,
                    effective_cost=excluded.effective_cost,
                    score=excluded.score,
                    tier_action=excluded.tier_action,
                    status=CASE WHEN listings.status IN ('approved', 'contacted') THEN listings.status ELSE excluded.status END,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (
                    item.fingerprint,
                    clean_url,
                    item.listing.portal,
                    item.listing.external_id,
                    item.listing.title,
                    item.listing.address,
                    item.enrichment.postcode or item.listing.postcode,
                    item.listing.monthly_rent,
                    item.score.effective_monthly_cost,
                    item.listing.bedrooms,
                    item.score.total_score,
                    item.score.tier_action,
                    item.status,
                    json.dumps(payload_dict),
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO seen_urls (url, fingerprint, first_seen_at) VALUES (?, ?, ?)",
                (clean_url, item.fingerprint, now),
            )

    def set_telegram_message_id(self, fingerprint: str, message_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE listings SET telegram_message_id = ?, updated_at = ? WHERE fingerprint = ?",
                (message_id, datetime.utcnow().isoformat(), fingerprint),
            )

    def record_vote(
        self, fingerprint: str, user_id: str, user_name: str, vote: str
    ) -> Dict[str, List[str]]:
        now = datetime.utcnow().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO votes (fingerprint, user_id, user_name, vote, voted_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint, user_id) DO UPDATE SET
                    vote=excluded.vote,
                    user_name=excluded.user_name,
                    voted_at=excluded.voted_at
                """,
                (fingerprint, str(user_id), user_name, vote, now),
            )
            rows = conn.execute(
                "SELECT user_name, vote FROM votes WHERE fingerprint = ?", (fingerprint,)
            ).fetchall()

        tally: Dict[str, List[str]] = {"yes": [], "no": [], "info": []}
        for r in rows:
            if r["vote"] in tally:
                tally[r["vote"]].append(r["user_name"])
        return tally

    def get_votes(self, fingerprint: str) -> Dict[str, List[str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_name, vote FROM votes WHERE fingerprint = ?", (fingerprint,)
            ).fetchall()
        tally: Dict[str, List[str]] = {"yes": [], "no": [], "info": []}
        for r in rows:
            if r["vote"] in tally:
                tally[r["vote"]].append(r["user_name"])
        return tally

    def update_status(self, fingerprint: str, status: str, outreach_sent: Optional[bool] = None) -> None:
        now = datetime.utcnow().isoformat()
        with self._connect() as conn:
            if outreach_sent is None:
                conn.execute(
                    "UPDATE listings SET status = ?, updated_at = ? WHERE fingerprint = ?",
                    (status, now, fingerprint),
                )
            else:
                conn.execute(
                    "UPDATE listings SET status = ?, outreach_sent = ?, updated_at = ? WHERE fingerprint = ?",
                    (status, 1 if outreach_sent else 0, now, fingerprint),
                )

    def get_pending_digest_items(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM listings
                WHERE tier_action = 'digest' AND digest_sent = 0
                ORDER BY score DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_digest_sent(self, fingerprints: List[str]) -> None:
        if not fingerprints:
            return
        with self._connect() as conn:
            placeholders = ",".join("?" for _ in fingerprints)
            conn.execute(
                f"UPDATE listings SET digest_sent = 1 WHERE fingerprint IN ({placeholders})",
                fingerprints,
            )

    def get_recent_summary(self, limit: int = 10) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT fingerprint, title, address, monthly_rent, effective_cost, score, status, url "
                "FROM listings ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
