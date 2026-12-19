from __future__ import annotations

import asyncio
import json
import sys

from .config import load_settings
from .pipeline import ListingPipeline, serialize_processed
from .sheets_sync import SheetsSync
from .storage import Storage


async def _check(url: str) -> None:
    settings = load_settings()
    storage = Storage(settings.db_path)
    sheets = SheetsSync(settings)
    pipeline = ListingPipeline(settings, storage, sheets)
    item = await pipeline.process_url(url, force=True)
    if not item:
        print("Failed to process listing.")
        return
    print(json.dumps(serialize_processed(item), indent=2))


async def _scan(search_url: str, limit: int = 20) -> None:
    settings = load_settings()
    storage = Storage(settings.db_path)
    sheets = SheetsSync(settings)
    pipeline = ListingPipeline(settings, storage, sheets)

    urls = await pipeline.scraper.fetch_search_listing_urls(search_url, max_listings=limit)
    print(f"Found {len(urls)} listings on search page.")
    for i, u in enumerate(urls, 1):
        try:
            item = await pipeline.process_url(u, force=False)
            if item is None:
                print(f"[{i}/{len(urls)}] SKIP (already seen/duplicate): {u}")
            else:
                print(
                    f"[{i}/{len(urls)}] {item.score.total_score:3d}/100 [{item.score.tier_action:13s}] "
                    f"£{item.listing.monthly_rent or '?'} — {item.listing.address or item.listing.title} ({u})"
                )
        except Exception as exc:
            print(f"[{i}/{len(urls)}] ERROR on {u}: {exc}")
        await asyncio.sleep(1.5)


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[1] not in ("check", "scan"):
        print("Usage:")
        print("  python -m src.cli check <listing_url>")
        print("  python -m src.cli scan <search_results_url> [limit]")
        sys.exit(1)

    cmd = sys.argv[1]
    url = sys.argv[2]
    if cmd == "check":
        asyncio.run(_check(url))
    else:
        limit = int(sys.argv[3]) if len(sys.argv) >= 4 and sys.argv[3].isdigit() else 20
        asyncio.run(_scan(url, limit=limit))


if __name__ == "__main__":
    main()
