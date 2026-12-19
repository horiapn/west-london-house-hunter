from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from typing import Dict, List, Optional

import gspread
import httpx
from google.oauth2.service_account import Credentials

from .config import Settings
from .models import ProcessedListing

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

HEADERS = [
    "Fingerprint",
    "Updated",
    "Score",
    "Status",
    "Votes (Yes/No)",
    "Area / Hub",
    "Walk to Hub (m)",
    "Beds",
    "Listed Rent (£)",
    "Eff. incl. Bills (£)",
    "Furnished",
    "Move-In",
    "Imperial (m)",
    "Bushey (m)",
    "KO (m)",
    "Los Banditos (m)",
    "Honest Take",
    "Red Flags / Notes",
    "Agent Phone",
    "Agent Email",
    "Link",
]


class SheetsSync:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._sheet = None

    def is_webhook_configured(self) -> bool:
        return bool(self.settings.google_sheets_webhook_url)

    def is_service_account_configured(self) -> bool:
        if not self.settings.google_sheet_id:
            return False
        if self.settings.google_service_account_json:
            return True
        return os.path.exists(self.settings.google_service_account_file)

    def is_configured(self) -> bool:
        return self.is_webhook_configured() or self.is_service_account_configured()

    def _get_worksheet(self):
        if self._sheet is not None:
            return self._sheet

        if self.settings.google_service_account_json:
            info = json.loads(self.settings.google_service_account_json)
            creds = Credentials.from_service_account_info(info, scopes=SCOPES)
        else:
            creds = Credentials.from_service_account_file(
                self.settings.google_service_account_file, scopes=SCOPES
            )
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(self.settings.google_sheet_id)
        ws = sh.sheet1
        first_row = ws.row_values(1)
        if not first_row:
            ws.append_row(HEADERS, value_input_option="USER_ENTERED")
        self._sheet = ws
        return ws

    def _build_row(self, item: ProcessedListing, votes: Optional[Dict[str, List[str]]] = None) -> List:
        v = votes or {"yes": [], "no": [], "info": []}
        vote_str = f"{len(v['yes'])}👍 / {len(v['no'])}👎"
        e = item.enrichment
        l = item.listing
        s = item.score
        vis = item.vision

        flags_str = "; ".join(s.hard_reject_reasons + s.penalty_reasons + vis.red_flags)
        move_in = l.available_from.isoformat() if l.available_from else (l.available_raw or "Unknown")

        return [
            item.fingerprint,
            datetime.utcnow().strftime("%Y-%m-%d %H:%M"),
            s.total_score,
            item.status.upper(),
            vote_str,
            e.nearest_hub_badge or e.borough or l.address[:35],
            e.walk_to_hub_minutes if e.walk_to_hub_minutes is not None else "",
            l.bedrooms or "",
            l.monthly_rent or "",
            s.effective_monthly_cost or "",
            l.furnished_status,
            move_in,
            e.commutes.get("imperial").minutes if e.commutes.get("imperial") and e.commutes.get("imperial").minutes else "",
            e.commutes.get("bushey").minutes if e.commutes.get("bushey") and e.commutes.get("bushey").minutes else "",
            e.commutes.get("ko").minutes if e.commutes.get("ko") and e.commutes.get("ko").minutes else "",
            e.commutes.get("los_banditos").minutes if e.commutes.get("los_banditos") and e.commutes.get("los_banditos").minutes else "",
            vis.honest_take,
            flags_str,
            l.agent_phone or "",
            l.agent_email or "",
            l.url,
        ]

    def _upsert_sync(self, item: ProcessedListing, votes: Optional[Dict[str, List[str]]] = None) -> None:
        ws = self._get_worksheet()
        row = self._build_row(item, votes)

        cell = ws.find(item.fingerprint, in_column=1)
        if cell:
            ws.update(f"A{cell.row}:U{cell.row}", [row], value_input_option="USER_ENTERED")
        else:
            ws.append_row(row, value_input_option="USER_ENTERED")

    def _update_votes_and_status_sync(
        self, fingerprint: str, status: str, votes: Dict[str, List[str]]
    ) -> None:
        ws = self._get_worksheet()
        cell = ws.find(fingerprint, in_column=1)
        if cell:
            vote_str = f"{len(votes['yes'])}👍 / {len(votes['no'])}👎"
            ws.update(
                f"D{cell.row}:E{cell.row}",
                [[status.upper(), vote_str]],
                value_input_option="USER_ENTERED",
            )

    async def _post_webhook(self, payload: Dict) -> None:
        payload["secret"] = self.settings.google_sheets_webhook_secret
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.post(self.settings.google_sheets_webhook_url, json=payload)
            if resp.status_code >= 400:
                logger.error("Sheets webhook HTTP %s: %s", resp.status_code, resp.text[:200])

    async def upsert(self, item: ProcessedListing, votes: Optional[Dict[str, List[str]]] = None) -> None:
        if not self.is_configured():
            return
        try:
            if self.is_webhook_configured():
                await self._post_webhook(
                    {
                        "action": "upsert",
                        "headers": HEADERS,
                        "fingerprint": item.fingerprint,
                        "row": self._build_row(item, votes),
                    }
                )
            elif self.is_service_account_configured():
                await asyncio.to_thread(self._upsert_sync, item, votes)
        except Exception as exc:
            logger.error("Google Sheets upsert failed: %s", exc)

    async def update_votes_and_status(
        self, fingerprint: str, status: str, votes: Dict[str, List[str]]
    ) -> None:
        if not self.is_configured():
            return
        try:
            if self.is_webhook_configured():
                vote_str = f"{len(votes['yes'])}👍 / {len(votes['no'])}👎"
                await self._post_webhook(
                    {
                        "action": "update_status",
                        "fingerprint": fingerprint,
                        "status": status.upper(),
                        "votes": vote_str,
                    }
                )
            elif self.is_service_account_configured():
                await asyncio.to_thread(self._update_votes_and_status_sync, fingerprint, status, votes)
        except Exception as exc:
            logger.error("Google Sheets status update failed: %s", exc)
