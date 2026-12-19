from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Dict, List, Optional, Tuple

from .config import Settings

logger = logging.getLogger(__name__)


def build_enquiry_message(settings: Settings, payload: Dict) -> Tuple[str, str]:
    """Return (subject, body) tailored for UK letting agents / OpenRent landlords."""
    title = payload.get("title") or payload.get("address") or "your property"
    address = payload.get("address") or title
    url = payload.get("url") or ""
    questions: List[str] = payload.get("ask_agent_questions") or []

    subject = f"Viewing Enquiry: {address} (Late Feb 2027 Move-In — 4 Reliable Tenants)"

    q_block = ""
    if questions:
        formatted = "\n".join(f"- {q}" for q in questions[:3])
        q_block = f"\nBefore viewing, could you also kindly confirm:\n{formatted}\n"

    body = (
        f"Hello,\n\n"
        f"We are very interested in arranging a viewing for {address} ({url}).\n\n"
        f"A quick summary of our group:\n"
        f"- {settings.group_tenant_profile}\n"
        f"- Ideal move-in date: around {settings.target_move_in_date.strftime('%d %B %Y')} "
        f"(flexible in the second half of February; must move before {settings.move_out_deadline.strftime('%d %B %Y')}).\n"
        f"- Ready to view promptly (weekday evenings or weekends, and some weekday daytime slots).\n"
        f"{q_block}\n"
        f"Please let us know what viewing times are available — we are happy to call the office as well.\n\n"
        f"Best regards,\n"
        f"{settings.group_intro_name}\n"
    )
    return subject, body


def _send_smtp_sync(
    settings: Settings, to_email: str, subject: str, body: str
) -> None:
    msg = EmailMessage()
    msg["From"] = settings.gmail_address
    msg["To"] = to_email
    if settings.housemate_cc_emails:
        msg["Cc"] = ", ".join(settings.housemate_cc_emails)
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as server:
        server.login(settings.gmail_address, settings.gmail_app_password)
        server.send_message(msg)


async def execute_outreach(
    settings: Settings, payload: Dict
) -> Tuple[bool, str, str, str]:
    """
    Returns (email_sent, status_note, subject, body).
    Sends email automatically ONLY if OUTREACH_AUTO_SEND=true, Gmail is configured,
    and an agent_email exists; otherwise returns the ready-to-paste draft.
    """
    subject, body = build_enquiry_message(settings, payload)
    agent_email: Optional[str] = payload.get("agent_email")

    if (
        settings.outreach_auto_send
        and agent_email
        and settings.gmail_address
        and settings.gmail_app_password
    ):
        try:
            await asyncio.to_thread(_send_smtp_sync, settings, agent_email, subject, body)
            return True, f"Email auto-sent to `{agent_email}` (CC'd group).", subject, body
        except Exception as exc:
            logger.error("SMTP outreach failed: %s", exc)
            return False, f"Auto-email failed ({exc}); use copy-paste draft below.", subject, body

    if agent_email and not settings.outreach_auto_send:
        return (
            False,
            f"Draft ready for `{agent_email}` (set `OUTREACH_AUTO_SEND=true` to auto-send).",
            subject,
            body,
        )
    return (
        False,
        "Portal listing has no direct agent email — copy/paste the enquiry below or call the agent now!",
        subject,
        body,
    )
