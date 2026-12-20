from __future__ import annotations

import html
import json
import logging
from typing import Dict, List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.ext import (
    AIORateLimiter,
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from .config import Settings
from .models import ProcessedListing
from .outreach import execute_outreach
from .pipeline import ListingPipeline
from .scraper import PortalBlockedError, detect_portal, is_single_listing_url
from .sheets_sync import SheetsSync
from .storage import Storage

logger = logging.getLogger(__name__)


def _esc(text: object) -> str:
    return html.escape(str(text or ""))


def build_vote_keyboard(
    fingerprint: str, votes: Optional[Dict[str, List[str]]] = None
) -> InlineKeyboardMarkup:
    v = votes or {"yes": [], "no": [], "info": []}
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"👍 Interested ({len(v['yes'])})", callback_data=f"vote:{fingerprint}:yes"
                ),
                InlineKeyboardButton(
                    f"👎 Pass ({len(v['no'])})", callback_data=f"vote:{fingerprint}:no"
                ),
                InlineKeyboardButton(
                    f"❓ Info ({len(v['info'])})", callback_data=f"vote:{fingerprint}:info"
                ),
            ]
        ]
    )


def format_alert_html(item: ProcessedListing, votes: Optional[Dict[str, List[str]]] = None) -> str:
    l = item.listing
    e = item.enrichment
    s = item.score
    v = item.vision

    badge = "🔥" if s.total_score >= 82 else ("✅" if s.total_score >= 75 else "📋")
    header_tag = ""
    if item.price_drop_from:
        header_tag = f" 📉 <b>PRICE DROP</b> (was £{item.price_drop_from:,})"

    rent_str = f"£{l.monthly_rent:,}/mo" if l.monthly_rent else "Rent TBC"
    eff_str = f" (~£{s.effective_monthly_cost:,}/mo eff. incl. bills)" if s.effective_monthly_cost else ""
    walk_parts: List[str] = []
    if e.nearest_hub_name and e.walk_to_hub_minutes is not None:
        walk_parts.append(
            f"<b>{e.walk_to_hub_minutes:.0f}m</b> to {_esc(e.nearest_hub_name)} ({', '.join(e.nearest_hub_lines)})"
        )
    if e.second_hub_name and e.walk_to_second_hub_minutes is not None:
        walk_parts.append(
            f"<b>{e.walk_to_second_hub_minutes:.0f}m</b> to {_esc(e.second_hub_name)} ({', '.join(e.second_hub_lines)})"
        )
    walk_str = " · ".join(walk_parts) if walk_parts else "Station walk TBC"
    move_in = l.available_from.strftime("%d %b %Y") if l.available_from else (l.available_raw or "TBC")

    imp = e.commutes.get("imperial")
    commute_line = (
        f"Imperial: <b>{imp.minutes}m</b>"
        if imp and imp.minutes is not None
        else "Imperial: N/A"
    )

    lines = [
        f"{badge} <b>{s.total_score}/100</b> — {_esc(l.address or l.title)}{header_tag}",
        f"📍 {_esc(e.nearest_hub_badge or e.borough or 'West London')} | 🚶 {walk_str}",
        f"💷 <b>{rent_str}</b>{eff_str} | 🛏 {l.bedrooms or '?'} bed | 🛋 {_esc(l.furnished_status)} | 📅 {_esc(move_in)}",
    ]

    if s.suggested_room_split:
        split_str = " · ".join(f"{_esc(k)} £{v:,}" for k, v in s.suggested_room_split.items())
        lines.append(f"🏠 <i>Est. room split (incl. bills):</i> {split_str}")

    if e.nearest_gym_name:
        lines.append(
            f"🏋️ Nearest gym: {_esc(e.nearest_gym_name)} ({e.nearest_gym_walk_minutes:.0f}m walk)"
        )

    lines.append(f"🚇 <i>Info commute:</i> {commute_line}")

    if s.summary_flags:
        lines.append("🏷 " + " | ".join(_esc(f) for f in s.summary_flags[:6]))

    lines.append(
        f"\n<b>Score Breakdown:</b>\n"
        f"• Light & Lounge: {s.light_and_living_pts}/18 · Station Walk: {s.station_and_commute_pts}/16\n"
        f"• Specs/Appliances: {s.specs_and_appliances_pts}/18 · Kitchen/Finish/Rooms: {s.kitchen_condition_layout_pts}/16\n"
        f"• Price: {s.price_value_pts}/15 · Late-Feb Timing: {s.move_in_pts}/9 · Quiet Street: {s.street_quietness_pts}/8"
        + (f" · Penalties: {s.penalties:+.0f}" if s.penalties else "")
    )

    if s.biggest_losses:
        lines.append(
            "📉 <b>Biggest Point Losses:</b> " + " · ".join(_esc(x) for x in s.biggest_losses)
        )

    if s.hard_reject_reasons:
        lines.append("🚫 <b>Hard flags:</b> " + "; ".join(_esc(r) for r in s.hard_reject_reasons))

    if v.honest_take:
        lines.append(f"\n🧠 <b>AI Honest Take:</b>\n{_esc(v.honest_take)}")

    if v.ask_agent_questions:
        q_str = "\n".join(f"• {_esc(q)}" for q in v.ask_agent_questions[:3])
        lines.append(f"\n❓ <b>Ask the Agent:</b>\n{q_str}")

    if l.agent_phone:
        lines.append(f"\n📞 <b>Agent:</b> {_esc(l.agent_name or 'Agency')} — <code>{_esc(l.agent_phone)}</code>")

    lines.append(f"🔗 <a href=\"{html.escape(l.url, quote=True)}\">Open Listing ({_esc(l.portal)})</a>")

    if votes:
        yes_names = ", ".join(votes["yes"]) if votes["yes"] else "none"
        no_names = ", ".join(votes["no"]) if votes["no"] else "none"
        lines.append(f"\n🗳 <b>Votes:</b> 👍 {_esc(yes_names)} | 👎 {_esc(no_names)}")

    return "\n".join(lines)


class HouseHunterBot:
    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        sheets: SheetsSync,
        pipeline: ListingPipeline,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.sheets = sheets
        self.pipeline = pipeline
        self.app: Optional[Application] = None

    def build_application(self) -> Optional[Application]:
        if not self.settings.telegram_bot_token:
            logger.warning("TELEGRAM_BOT_TOKEN not set — Telegram bot disabled.")
            return None

        app = (
            Application.builder()
            .token(self.settings.telegram_bot_token)
            .rate_limiter(AIORateLimiter(max_retries=3))
            .build()
        )
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("chatid", self.cmd_chatid))
        app.add_handler(CommandHandler("check", self.cmd_check))
        app.add_handler(CommandHandler("scan", self.cmd_scan))
        app.add_handler(CommandHandler("recent", self.cmd_recent))
        app.add_handler(CommandHandler("digest", self.cmd_digest))
        app.add_handler(CallbackQueryHandler(self.on_vote_callback, pattern=r"^vote:"))
        self.app = app
        return app

    async def send_listing_alert(self, item: ProcessedListing, chat_id: Optional[str] = None) -> None:
        if not self.app:
            return
        target_chat = chat_id or self.settings.telegram_chat_id
        if not target_chat:
            logger.warning("TELEGRAM_CHAT_ID not set — cannot send alert.")
            return

        # Send the score card + voting buttons FIRST, then attach the curated photo album(s) as a reply
        # so the score/summary is immediately visible and linked cleanly even if multiple listings arrive at once.
        votes = self.storage.get_votes(item.fingerprint)
        msg_html = format_alert_html(item, votes=votes)
        markup = None if item.score.hard_rejected else build_vote_keyboard(item.fingerprint, votes)
        sent = await self.app.bot.send_message(
            chat_id=target_chat,
            text=msg_html,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup,
        )
        self.storage.set_telegram_message_id(item.fingerprint, sent.message_id)

        # Always guarantee the floorplan goes first, followed by Gemini Vision's curated room photos
        # (up to 15: 1 floorplan + up to 14 distinct room picks, each labelled cleanly).
        media_pairs: List[tuple] = []
        seen_urls = set()

        def _add_media(u: str, label: str = "") -> None:
            if u not in seen_urls:
                seen_urls.add(u)
                media_pairs.append((u, label))

        if item.listing.floorplan_urls:
            _add_media(item.listing.floorplan_urls[0], "Floorplan")

        if item.vision.selected_photo_urls:
            labels = item.vision.selected_photo_labels or [""] * len(item.vision.selected_photo_urls)
            for u, lbl in zip(item.vision.selected_photo_urls, labels):
                _add_media(u, lbl)
                if len(media_pairs) >= 15:
                    break
        else:
            for u in item.listing.photo_urls:
                _add_media(u, "")
                if len(media_pairs) >= 10:
                    break

        if len(media_pairs) == 1:
            u, lbl = media_pairs[0]
            try:
                await self.app.bot.send_photo(
                    chat_id=target_chat,
                    photo=u,
                    caption=lbl or None,
                    reply_to_message_id=sent.message_id,
                )
            except Exception as exc:
                logger.debug("Single photo send failed (non-fatal): %s", exc)
        elif len(media_pairs) >= 2:
            # Telegram albums accept up to 10 photos per message — split cleanly if 11–15 curated rooms
            for i in range(0, len(media_pairs), 10):
                chunk = media_pairs[i : i + 10]
                try:
                    if len(chunk) == 1:
                        u, lbl = chunk[0]
                        await self.app.bot.send_photo(
                            chat_id=target_chat,
                            photo=u,
                            caption=lbl or None,
                            reply_to_message_id=sent.message_id,
                        )
                    else:
                        await self.app.bot.send_media_group(
                            chat_id=target_chat,
                            media=[InputMediaPhoto(media=u, caption=lbl or None) for u, lbl in chunk],
                            reply_to_message_id=sent.message_id,
                        )
                except Exception as exc:
                    logger.debug("Media group chunk %d failed (non-fatal): %s", i // 10, exc)

    async def send_daily_digest(self, chat_id: Optional[str] = None) -> int:
        if not self.app:
            return 0
        target_chat = chat_id or self.settings.telegram_chat_id
        if not target_chat:
            return 0
        pending = self.storage.get_pending_digest_items()
        if not pending:
            return 0

        lines = ["📬 <b>Daily Backup Digest (60–74/100)</b>\n"]
        fps: List[str] = []
        for row in pending[:10]:
            fps.append(row["fingerprint"])
            rent = f"£{row['monthly_rent']:,}" if row["monthly_rent"] else "?"
            eff = f" (~£{row['effective_cost']:,} eff.)" if row["effective_cost"] else ""
            lines.append(
                f"• <b>{row['score']}/100</b> — {_esc(row['address'] or row['title'])} "
                f"({rent}{eff}) — <a href=\"{html.escape(row['url'], quote=True)}\">Link</a>"
            )

        await self.app.bot.send_message(
            chat_id=target_chat,
            text="\n".join(lines),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        self.storage.mark_digest_sent(fps)
        return len(fps)

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(
            "🏠 West London House Hunter is live!\n\n"
            "Commands:\n"
            "• /check <listing_url> — score & inspect any single property link\n"
            "• /scan <search_url> — sweep existing listings on a Rightmove/OpenRent/Zoopla search page\n"
            "• /recent — see recently scored houses\n"
            "• /digest — send pending 60–74 backup properties\n"
            "• /chatid — show this chat's ID for setup"
        )

    async def cmd_chatid(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        cid = update.effective_chat.id
        await update.message.reply_text(
            f"This chat's `TELEGRAM_CHAT_ID` is:\n`{cid}`", parse_mode=ParseMode.MARKDOWN
        )

    async def send_manual_portal_alert(
        self, item: ProcessedListing, chat_id: Optional[str] = None
    ) -> None:
        """Forward enriched OpenRent/Zoopla email alerts with cost, TfL commutes & vote buttons."""
        if not self.app:
            return
        target_chat = chat_id or self.settings.telegram_chat_id
        if not target_chat:
            return

        l = item.listing
        e = item.enrichment
        s = item.score
        rent_str = f"£{l.monthly_rent:,}/mo" if l.monthly_rent else "Rent in link"
        eff_str = f" (~£{s.effective_monthly_cost:,}/mo eff. incl. bills)" if s.effective_monthly_cost else ""
        walk_parts: List[str] = []
        if e.nearest_hub_name and e.walk_to_hub_minutes is not None:
            walk_parts.append(f"~{e.walk_to_hub_minutes:.0f}m to {_esc(e.nearest_hub_name)}")
        if e.second_hub_name and e.walk_to_second_hub_minutes is not None:
            walk_parts.append(f"~{e.walk_to_second_hub_minutes:.0f}m to {_esc(e.second_hub_name)}")
        walk_str = " · ".join(walk_parts) if walk_parts else _esc(e.borough or l.postcode or "West London")

        imp = e.commutes.get("imperial")
        commute_line = (
            f"Imperial: <b>{imp.minutes}m</b>"
            if imp and imp.minutes is not None
            else "Imperial: N/A"
        )
        votes = self.storage.get_votes(item.fingerprint)
        msg = (
            f"👀 <b>New {_esc(l.portal.title())} Alert (Quick Manual Photo Check)</b>\n"
            f"📌 {_esc(l.title)}\n"
            f"📍 {walk_str} | 💷 <b>{rent_str}</b>{eff_str} | 🛏 {l.bedrooms or '?'} bed\n"
            f"🚇 <i>Est. commutes:</i> {commute_line}\n"
            f"ℹ️ <i>{_esc(l.portal.title())} uses Human Verification, so photos weren't AI-scored — "
            f"open the link (or paste its Rightmove link with /check). Logged to Google Sheet.</i>\n"
            f"🔗 <a href=\"{html.escape(l.url, quote=True)}\">Open {_esc(l.portal.title())} Listing</a>"
        )
        sent = await self.app.bot.send_message(
            chat_id=target_chat,
            text=msg,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=False,
            reply_markup=build_vote_keyboard(item.fingerprint, votes),
        )
        self.storage.set_telegram_message_id(item.fingerprint, sent.message_id)

    async def cmd_check(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not context.args:
            await update.message.reply_text("Usage: `/check https://www.rightmove.co.uk/properties/...`", parse_mode=ParseMode.MARKDOWN)
            return
        url = context.args[0].strip()
        status_msg = await update.message.reply_text("🔎 Fetching photos, floorplan, TfL commutes & running Vision AI...")
        try:
            item = await self.pipeline.process_url(url, force=True)
            if not item:
                await status_msg.edit_text("Could not process that listing.")
                return
            await status_msg.delete()
            await self.send_listing_alert(item, chat_id=str(update.effective_chat.id))
        except PortalBlockedError as exc:
            await status_msg.edit_text(
                f"⚠️ <b>{_esc(exc.portal.title())} blocked automated access</b> (Human Verification / HTTP {exc.status_code}).\n\n"
                f"Rightmove &amp; OnTheMarket work 100% automatically — and most OpenRent properties are also cross-posted on Rightmove! "
                f"Try pasting the Rightmove link for this house with <code>/check</code> for full AI photo scoring.",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.exception("/check failed")
            await status_msg.edit_text(f"❌ Error checking listing: {exc}")

    async def cmd_scan(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        import asyncio as _asyncio

        if not context.args:
            await update.message.reply_text(
                "Usage: `/scan <Rightmove or OnTheMarket search results URL> [limit]`",
                parse_mode=ParseMode.MARKDOWN,
            )
            return
        search_url = context.args[0].strip()
        # If a user runs /scan on a single property link, handle it smoothly as /check!
        if is_single_listing_url(search_url):
            await self.cmd_check(update, context)
            return

        limit = 20
        if len(context.args) >= 2 and context.args[1].isdigit():
            limit = max(1, min(40, int(context.args[1])))

        chat_id = str(update.effective_chat.id)
        status_msg = await update.message.reply_text(f"🔍 Scanning search results (up to {limit} active listings)...")
        try:
            urls = await self.pipeline.scraper.fetch_search_listing_urls(search_url, max_listings=limit)
            if not urls:
                await status_msg.edit_text(
                    "⚠️ Couldn't find any listing links on that page — make sure it's a Rightmove or OnTheMarket search results URL."
                )
                return

            await status_msg.edit_text(f"📋 Found {len(urls)} listings — scoring each with TfL + Vision AI...")
            alerts = 0
            digests = 0
            skipped = 0
            already_seen = 0

            for u in urls:
                try:
                    item = await self.pipeline.process_url(u, force=False)
                    if item is None:
                        already_seen += 1
                    elif item.score.tier_action == "instant_alert":
                        alerts += 1
                        await self.send_listing_alert(item, chat_id=chat_id)
                    elif item.score.tier_action == "digest":
                        digests += 1
                    else:
                        skipped += 1
                except Exception as exc:
                    logger.warning("Scan failed for %s: %s", u, exc)
                await _asyncio.sleep(1.5)  # polite pacing

            await status_msg.edit_text(
                f"✅ <b>Market Scan Complete</b> ({len(urls)} found)\n"
                f"🔥 75+ Instant Alerts posted: <b>{alerts}</b>\n"
                f"📋 60–74 Backup (logged to Sheet / digest): <b>{digests}</b>\n"
                f"⏭️ <60 Skipped (logged to Sheet): <b>{skipped}</b>\n"
                f"♻️ Already seen/duplicates: <b>{already_seen}</b>",
                parse_mode=ParseMode.HTML,
            )
        except PortalBlockedError as exc:
            await status_msg.edit_text(
                f"⚠️ <b>{_esc(exc.portal.title())} uses browser Human Verification</b> (HTTP {exc.status_code}), so bulk <code>/scan</code> isn't supported on {_esc(exc.portal.title())}.\n\n"
                f"✅ Use <code>/scan</code> with <b>Rightmove</b> or <b>OnTheMarket</b> search URLs (which cover ~90% of West London listings, including most OpenRent properties!).\n"
                f"📬 Any new {_esc(exc.portal.title())} email alerts will still be forwarded straight to this chat automatically.",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.exception("/scan failed")
            await status_msg.edit_text(f"❌ Error scanning search URL: {exc}")

    async def cmd_recent(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        rows = self.storage.get_recent_summary(limit=8)
        if not rows:
            await update.message.reply_text("No listings processed yet. Try `/check <url>`!", parse_mode=ParseMode.MARKDOWN)
            return
        lines = ["📊 <b>Recent Scored Properties</b>\n"]
        for r in rows:
            rent = f"£{r['monthly_rent']:,}" if r["monthly_rent"] else "?"
            lines.append(
                f"• <b>{r['score']}/100</b> [{_esc(r['status'])}] — {_esc(r['address'] or r['title'])} "
                f"({rent}) <a href=\"{html.escape(r['url'], quote=True)}\">Open</a>"
            )
        await update.message.reply_text(
            "\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )

    async def cmd_digest(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        count = await self.send_daily_digest(chat_id=str(update.effective_chat.id))
        if count == 0:
            await update.message.reply_text("No pending 60–74 digest properties right now.")

    async def on_vote_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()

        parts = (query.data or "").split(":")
        if len(parts) != 3:
            return
        _, fingerprint, vote_choice = parts
        user = query.from_user
        user_name = user.first_name or user.username or str(user.id)

        tally = self.storage.record_vote(fingerprint, str(user.id), user_name, vote_choice)
        row = self.storage.get_existing_by_fingerprint(fingerprint)
        if not row:
            return

        # Update inline keyboard counters immediately
        try:
            await query.edit_message_reply_markup(
                reply_markup=build_vote_keyboard(fingerprint, tally)
            )
        except Exception:
            pass

        new_status = row["status"]
        yes_count = len(tally["yes"])
        threshold = self.settings.vote_approval_threshold

        # Trigger outreach once threshold is hit and outreach hasn't been sent yet
        if yes_count >= threshold and not row["outreach_sent"]:
            payload = json.loads(row["payload_json"])
            sent, note, subject, body = await execute_outreach(self.settings, payload)
            new_status = "contacted" if sent else "approved"
            self.storage.update_status(fingerprint, new_status, outreach_sent=True)
            await self.sheets.update_votes_and_status(fingerprint, new_status, tally)

            phone_line = (
                f"\n📞 <b>Call now:</b> <code>{_esc(payload.get('agent_phone'))}</code>"
                if payload.get("agent_phone")
                else ""
            )
            msg = (
                f"🚀 <b>Group Approved ({yes_count}/{threshold}+ 👍: {_esc(', '.join(tally['yes']))})!</b>\n"
                f"🏠 {_esc(payload.get('address') or payload.get('title'))}\n"
                f"✉️ {_esc(note)}{phone_line}\n"
                f"🔗 <a href=\"{html.escape(payload.get('url', ''), quote=True)}\">Open Listing</a>\n\n"
                f"<b>Ready-to-paste Enquiry Message:</b>\n"
                f"<pre>{_esc(body)}</pre>"
            )
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=msg,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        else:
            await self.sheets.update_votes_and_status(fingerprint, new_status, tally)
