from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import re
from dataclasses import dataclass
from email.message import Message
from typing import List, Set, Tuple

from bs4 import BeautifulSoup

from .config import Settings
from .storage import Storage

logger = logging.getLogger(__name__)


@dataclass
class AlertItem:
    url: str
    email_subject: str = ""
    email_snippet: str = ""

LISTING_URL_PATTERNS = [
    re.compile(r"https?://(?:www\.)?rightmove\.co\.uk/properties/\d+[^\s\"'<>]*", re.IGNORECASE),
    re.compile(r"https?://(?:www\.)?openrent\.co\.uk/property-to-rent/[^\s\"'<>]+", re.IGNORECASE),
    re.compile(r"https?://(?:www\.)?zoopla\.co\.uk/to-rent/details/\d+[^\s\"'<>]*", re.IGNORECASE),
    re.compile(r"https?://(?:www\.)?onthemarket\.com/details/\d+[^\s\"'<>]*", re.IGNORECASE),
]

PORTAL_SENDERS = ("rightmove", "zoopla", "openrent", "onthemarket")


def extract_listing_urls_from_text(text: str) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()
    for pat in LISTING_URL_PATTERNS:
        for match in pat.findall(text or ""):
            clean = match.rstrip(").,;\"'").split("?")[0]
            if clean not in seen:
                seen.add(clean)
                found.append(clean)
    return found


def _extract_email_body(msg: Message) -> str:
    parts: List[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html"):
                payload = part.get_payload(decode=True)
                if payload:
                    parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            parts.append(payload.decode(msg.get_content_charset() or "utf-8", errors="replace"))
    return "\n".join(parts)


class EmailAlertWatcher:
    """Watches the dedicated Gmail alert inbox over IMAP for instant property alerts."""

    def __init__(self, settings: Settings, storage: Storage) -> None:
        self.settings = settings
        self.storage = storage

    def is_configured(self) -> bool:
        return bool(self.settings.gmail_address and self.settings.gmail_app_password)

    def _poll_sync(self) -> List[Tuple[str, List[AlertItem]]]:
        if not self.is_configured():
            return []

        results: List[Tuple[str, List[AlertItem]]] = []
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        try:
            mail.login(self.settings.gmail_address, self.settings.gmail_app_password)
            mail.select("INBOX")
            status, data = mail.uid("search", None, "UNSEEN")
            if status != "OK" or not data or not data[0]:
                return []

            uids = data[0].split()
            for uid_bytes in uids[-30:]:  # cap per cycle
                uid = uid_bytes.decode("ascii")
                if self.storage.is_email_processed(uid):
                    continue

                st, msg_data = mail.uid("fetch", uid_bytes, "(RFC822)")
                if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    continue

                msg = email.message_from_bytes(msg_data[0][1])
                sender = (msg.get("From") or "").lower()
                raw_subject = str(msg.get("Subject") or "")
                subject = raw_subject.lower()
                body = _extract_email_body(msg)

                if any(p in sender or p in subject for p in PORTAL_SENDERS) or extract_listing_urls_from_text(body):
                    urls = extract_listing_urls_from_text(body)
                    if urls:
                        plain_text = BeautifulSoup(body, "html.parser").get_text(" ", strip=True)[:1200]
                        items = [
                            AlertItem(url=u, email_subject=raw_subject[:180], email_snippet=plain_text)
                            for u in urls
                        ]
                        results.append((uid, items))
                self.storage.mark_email_processed(uid)
        finally:
            try:
                mail.logout()
            except Exception:
                pass
        return results

    async def poll_new_alerts(self) -> List[AlertItem]:
        try:
            batches = await asyncio.to_thread(self._poll_sync)
        except Exception as exc:
            logger.error("IMAP poll error: %s", exc)
            return []

        all_items: List[AlertItem] = []
        seen: Set[str] = set()
        for _, items in batches:
            for it in items:
                if it.url not in seen:
                    seen.add(it.url)
                    all_items.append(it)
        return all_items

    async def poll_new_urls(self) -> List[str]:
        return [it.url for it in await self.poll_new_alerts()]
