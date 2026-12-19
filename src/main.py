from __future__ import annotations

import asyncio
import hmac
import logging
import re
import signal
from datetime import datetime, timezone
from typing import Optional

from aiohttp import web

from .config import load_settings
from .email_watcher import EmailAlertWatcher
from .pipeline import ListingPipeline
from .scraper import PortalBlockedError, detect_portal, is_single_listing_url
from .sheets_sync import SheetsSync
from .storage import Storage
from .telegram_bot import HouseHunterBot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("house_hunter")

PRICE_CHANGE_RE = re.compile(r"reduc|price drop|price change|lowered", re.IGNORECASE)


async def start_health_server(
    port: int,
    pipeline: Optional[ListingPipeline] = None,
    bot: Optional[HouseHunterBot] = None,
    ingest_secret: str = "",
) -> web.AppRunner:
    async def health(_request: web.Request) -> web.Response:
        return web.json_response(
            {"status": "ok", "service": "west-london-house-hunter", "utc": datetime.now(timezone.utc).isoformat()}
        )

    async def ingest(request: web.Request) -> web.Response:
        """
        Receives a listing page that a housemate opened in their own browser (Chrome extension
        or iPhone Safari Shortcut), so OpenRent/Zoopla listings get the full Vision + TfL + scoring pipeline.
        Nothing is fetched from the portal here: we only parse the HTML the user already loaded.
        """
        token = request.headers.get("X-Ingest-Secret", "")
        if not ingest_secret or not hmac.compare_digest(token, ingest_secret):
            return web.json_response({"error": "unauthorised"}, status=401)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON {url, html}"}, status=400)

        url = str(body.get("url") or "").split("#")[0].split("?")[0].rstrip("/")
        html = str(body.get("html") or "")
        if not is_single_listing_url(url) or not html:
            return web.json_response({"error": "not a single listing URL, or empty html"}, status=400)
        try:
            item = await pipeline.process_captured_html(url, html)
        except Exception as exc:
            logger.exception("Ingest failed for %s", url)
            return web.json_response({"error": str(exc)}, status=500)

        if item and bot:
            await bot.send_listing_alert(item)
        score = item.score.total_score if item else None
        return web.json_response({"ok": True, "portal": detect_portal(url), "score": score})

    app = web.Application(client_max_size=10 * 1024 * 1024)
    app.router.add_get("/health", health)
    app.router.add_get("/", health)
    if pipeline is not None:
        app.router.add_post("/ingest", ingest)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health server listening on port %d", port)
    return runner


async def email_poll_loop(
    watcher: EmailAlertWatcher,
    pipeline: ListingPipeline,
    bot: HouseHunterBot,
    storage: Storage,
    interval_seconds: int,
    stop_event: asyncio.Event,
) -> None:
    if not watcher.is_configured():
        logger.info("Gmail IMAP watcher not configured yet (running Telegram-only mode).")
        return

    logger.info("Starting IMAP alert watcher (polling every %ds)", interval_seconds)
    while not stop_event.is_set():
        try:
            batches = await watcher.poll_new_batches()
            for email_uid, alerts in batches:
                batch_had_transient_error = False
                for alert in alerts:
                    try:
                        price_change = bool(
                            PRICE_CHANGE_RE.search(f"{alert.email_subject} {alert.email_snippet}")
                        )
                        item = await pipeline.process_url(alert.url, allow_seen=price_change)
                        if (
                            item
                            and not item.score.hard_rejected
                            and (item.score.tier_action == "instant_alert" or item.price_drop_from)
                        ):
                            await bot.send_listing_alert(item)
                    except PortalBlockedError as exc:
                        logger.info(
                            "Portal blocked (%s) — enriching from email metadata: %s", exc.portal, alert.url
                        )
                        manual_item = await pipeline.process_blocked_email_alert(
                            url=alert.url,
                            subject=alert.email_subject,
                            snippet=alert.email_snippet,
                        )
                        if manual_item and not manual_item.score.hard_rejected:
                            await bot.send_manual_portal_alert(manual_item)
                    except Exception as exc:
                        batch_had_transient_error = True
                        logger.exception("Failed processing URL %s: %s", alert.url, exc)

                # Mark email processed & \Seen after success, or retry with exponential backoff up to 6 hours
                if not batch_had_transient_error:
                    storage.mark_email_processed(email_uid)
                    await watcher.mark_seen_on_server(email_uid)
                else:
                    attempts, expired = storage.record_email_retry(email_uid, max_hours=6.0)
                    if expired:
                        logger.error(
                            "Giving up on email UID %s after %d attempts (>6h) — marking processed.",
                            email_uid,
                            attempts,
                        )
                        storage.mark_email_processed(email_uid)
                        await watcher.mark_seen_on_server(email_uid)
                    else:
                        logger.warning(
                            "Transient error on email UID %s (attempt %d) — scheduled backoff retry.",
                            email_uid,
                            attempts,
                        )
        except Exception as exc:
            logger.exception("Email poll loop error: %s", exc)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass


async def daily_digest_loop(
    bot: HouseHunterBot, digest_hour_utc: int, stop_event: asyncio.Event
) -> None:
    last_sent_date = None
    while not stop_event.is_set():
        now = datetime.now(timezone.utc)
        if now.hour == digest_hour_utc and last_sent_date != now.date():
            try:
                count = await bot.send_daily_digest()
                if count:
                    logger.info("Sent daily digest with %d properties", count)
                last_sent_date = now.date()
            except Exception as exc:
                logger.exception("Daily digest error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=300)
        except asyncio.TimeoutError:
            pass


async def run() -> None:
    settings = load_settings()
    storage = Storage(settings.db_path)
    sheets = SheetsSync(settings)
    pipeline = ListingPipeline(settings, storage, sheets)
    watcher = EmailAlertWatcher(settings, storage)
    bot = HouseHunterBot(settings, storage, sheets, pipeline)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    tg_app = bot.build_application()
    health_runner = await start_health_server(settings.port, pipeline, bot, settings.ingest_secret)

    if tg_app:
        await tg_app.initialize()
        await tg_app.start()
        await tg_app.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram bot polling started.")

    bg_tasks = [
        asyncio.create_task(
            email_poll_loop(watcher, pipeline, bot, storage, settings.imap_poll_seconds, stop_event)
        ),
        asyncio.create_task(daily_digest_loop(bot, settings.digest_hour_utc, stop_event)),
    ]

    await stop_event.wait()
    logger.info("Shutting down gracefully...")

    for t in bg_tasks:
        t.cancel()
    await asyncio.gather(*bg_tasks, return_exceptions=True)

    if tg_app:
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()

    await health_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
