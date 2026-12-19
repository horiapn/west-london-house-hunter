from __future__ import annotations

import asyncio
import logging
import signal
from datetime import datetime, timezone

from aiohttp import web

from .config import load_settings
from .email_watcher import EmailAlertWatcher
from .pipeline import ListingPipeline
from .scraper import PortalBlockedError
from .sheets_sync import SheetsSync
from .storage import Storage
from .telegram_bot import HouseHunterBot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("house_hunter")


async def start_health_server(port: int) -> web.AppRunner:
    async def health(_request: web.Request) -> web.Response:
        return web.json_response(
            {"status": "ok", "service": "west-london-house-hunter", "utc": datetime.now(timezone.utc).isoformat()}
        )

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/", health)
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
    interval_seconds: int,
    stop_event: asyncio.Event,
) -> None:
    if not watcher.is_configured():
        logger.info("Gmail IMAP watcher not configured yet (running Telegram-only mode).")
        return

    logger.info("Starting IMAP alert watcher (polling every %ds)", interval_seconds)
    while not stop_event.is_set():
        try:
            alerts = await watcher.poll_new_alerts()
            for alert in alerts:
                try:
                    item = await pipeline.process_url(alert.url)
                    if item and (item.score.tier_action == "instant_alert" or item.price_drop_from):
                        await bot.send_listing_alert(item)
                except PortalBlockedError as exc:
                    logger.info("Portal blocked (%s) — enriching from email metadata: %s", exc.portal, alert.url)
                    manual_item = await pipeline.process_blocked_email_alert(
                        url=alert.url,
                        subject=alert.email_subject,
                        snippet=alert.email_snippet,
                    )
                    if manual_item:
                        await bot.send_manual_portal_alert(manual_item)
                except Exception as exc:
                    logger.exception("Failed processing URL %s: %s", alert.url, exc)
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

    health_runner = await start_health_server(settings.port)
    tg_app = bot.build_application()

    if tg_app:
        await tg_app.initialize()
        await tg_app.start()
        await tg_app.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram bot polling started.")

    bg_tasks = [
        asyncio.create_task(
            email_poll_loop(watcher, pipeline, bot, settings.imap_poll_seconds, stop_event)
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
