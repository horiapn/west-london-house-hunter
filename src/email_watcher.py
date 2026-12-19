from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from email.message import Message
from typing import Dict, List, Set, Tuple

from bs4 import BeautifulSoup

from .config import Settings
from .storage import Storage

logger = logging.getLogger(__name__)


@dataclass
class AlertItem:
    url: str
    email_subject: str = ""
    email_snippet: str = ""
    email_uid: str = ""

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
            clean = match.rstrip(").,;\"'").split("?")[0].rstrip("/")
            if clean not in seen:
                seen.add(clean)
                found.append(clean)
    return found


def per_listing_snippets(body: str, urls: List[str], max_chars: int = 600) -> Dict[str, str]:
    """
    Alert emails often bundle multiple listings. For each URL, find the smallest enclosing
    HTML block containing its price without overlapping another listing URL.
    """
    out: Dict[str, str] = {}
    soup = BeautifulSoup(body, "html.parser")
    for a in soup.find_all("a", href=True):
        found = extract_listing_urls_from_text(a["href"])
        if not found or found[0] not in urls or found[0] in out:
            continue
        url = found[0]
        node = a
        best = a.get_text(" ", strip=True)
        for _ in range(8):
            node = node.parent
            if node is None:
                break
            others = [u for u in extract_listing_urls_from_text(str(node)) if u != url]
            if others:
                break
            best = node.get_text(" ", strip=True)
            if "£" in best:
                break
        out[url] = best[:max_chars]
    return out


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
            # Search SINCE (not UNSEEN) so reading an email on your phone never hides it from the bot!
            # SQLite seen_emails prevents double-processing.
            since_str = (date.today() - timedelta(days=3)).strftime("%d-%b-%Y")
            status, data = mail.uid("search", None, f"(SINCE {since_str})")
            if status != "OK" or not data or not data[0]:
                return []

            uids = data[0].split()
            for uid_bytes in uids:
                uid = uid_bytes.decode("ascii")
                if self.storage.is_email_processed(uid):
                    continue
                if not self.storage.should_retry_email_now(uid):
                    continue

                st, msg_data = mail.uid("fetch", uid_bytes, "(BODY.PEEK[])")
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
                        snippets = per_listing_snippets(body, urls) if len(urls) > 1 else {}
                        items = [
                            AlertItem(
                                url=u,
                                email_subject=raw_subject[:180],
                                email_snippet=snippets.get(u, plain_text if len(urls) == 1 else ""),
                                email_uid=uid,
                            )
                            for u in urls
                        ]
                        results.append((uid, items))
                    else:
                        # Non-listing portal email (welcome/newsletter): safe to mark processed & seen immediately
                        self.storage.mark_email_processed(uid)
                        mail.uid("store", uid_bytes, "+FLAGS", "(\\Seen)")
                else:
                    self.storage.mark_email_processed(uid)
                    mail.uid("store", uid_bytes, "+FLAGS", "(\\Seen)")
        finally:
            try:
                mail.logout()
            except Exception:
                pass
        return results

    def _mark_seen_sync(self, uid: str) -> None:
        if not self.is_configured():
            return
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        try:
            mail.login(self.settings.gmail_address, self.settings.gmail_app_password)
            mail.select("INBOX")
            mail.uid("store", uid.encode("ascii"), "+FLAGS", "(\\Seen)")
        except Exception as exc:
            logger.debug("Could not mark IMAP uid %s seen: %s", uid, exc)
        finally:
            try:
                mail.logout()
            except Exception:
                pass

    async def mark_seen_on_server(self, uid: str) -> None:
        await asyncio.to_thread(self._mark_seen_sync, uid)

    async def poll_new_batches(self) -> List[Tuple[str, List[AlertItem]]]:
        """Return (email_uid, [AlertItem, ...]) batches so caller marks UIDs processed AFTER scoring."""
        try:
            return await asyncio.to_thread(self._poll_sync)
        except Exception as exc:
            logger.error("IMAP poll error: %s", exc)
            return []

    async def poll_new_alerts(self) -> List[AlertItem]:
        batches = await self.poll_new_batches()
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
