from __future__ import annotations

import logging
from typing import Dict, Optional

from .config import Settings
from .enrichment import Enricher
from .models import ProcessedListing
from .scoring import score_listing
from .scraper import ListingScraper, listing_from_email_alert
from .sheets_sync import SheetsSync
from .storage import Storage, compute_fingerprint
from .vision_llm import VisionReviewer, _fallback_text_assessment

logger = logging.getLogger(__name__)


def serialize_processed(item: ProcessedListing) -> Dict:
    l = item.listing
    e = item.enrichment
    v = item.vision
    s = item.score
    return {
        "fingerprint": item.fingerprint,
        "url": l.url,
        "portal": l.portal,
        "title": l.title,
        "address": l.address,
        "postcode": e.postcode or l.postcode,
        "borough": e.borough,
        "monthly_rent": l.monthly_rent,
        "effective_monthly_cost": s.effective_monthly_cost,
        "bills_included": l.bills_included,
        "est_council_tax": e.est_council_tax_monthly,
        "est_utilities": e.est_utilities_monthly,
        "bedrooms": l.bedrooms,
        "bathrooms": l.bathrooms,
        "furnished_status": l.furnished_status,
        "available_from": l.available_from.isoformat() if l.available_from else None,
        "available_raw": l.available_raw,
        "photo_urls": l.photo_urls,
        "floorplan_urls": l.floorplan_urls,
        "selected_photo_urls": v.selected_photo_urls,
        "agent_name": l.agent_name,
        "agent_phone": l.agent_phone,
        "agent_email": l.agent_email,
        "nearest_hub_name": e.nearest_hub_name,
        "nearest_hub_badge": e.nearest_hub_badge,
        "nearest_hub_lines": e.nearest_hub_lines,
        "walk_to_hub_minutes": e.walk_to_hub_minutes,
        "second_hub_name": e.second_hub_name,
        "second_hub_lines": e.second_hub_lines,
        "walk_to_second_hub_minutes": e.walk_to_second_hub_minutes,
        "commutes": {
            k: {"minutes": ci.minutes, "route": ci.route_summary}
            for k, ci in e.commutes.items()
        },
        "nearest_gym_name": e.nearest_gym_name,
        "nearest_gym_walk_minutes": e.nearest_gym_walk_minutes,
        "on_loud_main_road": e.on_loud_main_road,
        "near_railway_noise": e.near_railway_noise,
        "noise_details": e.noise_details,
        "quiet_pocket_match": e.quiet_pocket_match,
        "score": s.total_score,
        "breakdown": {
            "light_and_living": s.light_and_living_pts,
            "station_and_commute": s.station_and_commute_pts,
            "specs_and_appliances": s.specs_and_appliances_pts,
            "kitchen_condition_layout": s.kitchen_condition_layout_pts,
            "price_value": s.price_value_pts,
            "move_in": s.move_in_pts,
            "street_quietness": s.street_quietness_pts,
            "penalties": s.penalties,
        },
        "hard_rejected": s.hard_rejected,
        "hard_reject_reasons": s.hard_reject_reasons,
        "penalty_reasons": s.penalty_reasons,
        "biggest_losses": s.biggest_losses,
        "suggested_room_split": s.suggested_room_split,
        "summary_flags": s.summary_flags,
        "tier_action": s.tier_action,
        "honest_take": v.honest_take,
        "ask_agent_questions": v.ask_agent_questions,
        "red_flags": v.red_flags,
        "evidence_notes": v.evidence_notes,
        "price_drop_from": item.price_drop_from,
        "is_relisted": item.is_relisted,
    }


class ListingPipeline:
    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        sheets: SheetsSync,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.sheets = sheets
        self.scraper = ListingScraper()
        self.enricher = Enricher(settings)
        self.vision = VisionReviewer(settings)

    async def process_url(
        self, url: str, force: bool = False, allow_seen: bool = False
    ) -> Optional[ProcessedListing]:
        """allow_seen: re-fetch an already-seen URL (e.g. a 'price reduced' alert) to detect a drop."""
        if not force and not allow_seen and self.storage.is_url_seen(url):
            logger.info("Skipping already-seen URL: %s", url)
            return None

        logger.info("Fetching listing: %s", url)
        listing = await self.scraper.fetch_listing(url)
        return await self._process_listing(listing, force=force)

    async def process_captured_html(self, url: str, html: str) -> Optional[ProcessedListing]:
        """Score a listing page the user opened in their own browser (OpenRent/Zoopla), sent via /ingest."""
        listing = self.scraper.parse_html(url, html)
        return await self._process_listing(listing, force=True)

    async def _process_listing(self, listing, force: bool = False) -> Optional[ProcessedListing]:
        fp = compute_fingerprint(listing)

        existing = self.storage.get_existing_by_fingerprint(fp)
        price_drop_from: Optional[int] = None
        is_relisted = False

        if existing and not force:
            old_rent = existing.get("monthly_rent")
            same_url = (existing.get("url") or "").split("?")[0].rstrip("/") == listing.url.split("?")[0].rstrip("/")
            if old_rent and listing.monthly_rent:
                pct_diff = abs(listing.monthly_rent - old_rent) / max(1, old_rent)
                if not same_url and pct_diff > 0.15:
                    # Different rent by >15% on the same street is likely a different house, not a duplicate/drop
                    import hashlib as _hashlib
                    fp = _hashlib.sha256(f"{fp}|{listing.external_id or listing.url}".encode()).hexdigest()[:16]
                    existing = None
                elif listing.monthly_rent < old_rent:
                    price_drop_from = old_rent
                    logger.info("Price drop detected for %s: £%s -> £%s", fp, old_rent, listing.monthly_rent)
                else:
                    logger.info("Duplicate property across portals (%s) — skipping re-alert.", fp)
                    return None
            else:
                logger.info("Duplicate property across portals (%s) — skipping re-alert.", fp)
                return None

        enrichment = await self.enricher.enrich(listing)
        vision = await self.vision.review(listing)
        score = score_listing(listing, enrichment, vision, self.settings)

        status = "voting" if score.tier_action == "instant_alert" else (
            "digest" if score.tier_action == "digest" else "skipped"
        )

        item = ProcessedListing(
            fingerprint=fp,
            listing=listing,
            enrichment=enrichment,
            vision=vision,
            score=score,
            price_drop_from=price_drop_from,
            is_relisted=is_relisted,
            status=status,
        )

        payload = serialize_processed(item)
        self.storage.save_processed_listing(item, payload)
        await self.sheets.upsert(item, self.storage.get_votes(fp))
        logger.info(
            "Scored %s (%s) -> %d/100 [%s]",
            listing.address or listing.title,
            fp,
            score.total_score,
            score.tier_action,
        )
        return item

    async def process_blocked_email_alert(
        self, url: str, subject: str = "", snippet: str = ""
    ) -> Optional[ProcessedListing]:
        """Enrich a blocked-portal (OpenRent/Zoopla) email alert using email text + TfL/postcodes.io only."""
        if self.storage.is_url_seen(url):
            return None

        listing = listing_from_email_alert(url, subject=subject, snippet=snippet)
        fp = compute_fingerprint(listing)
        enrichment = await self.enricher.enrich(listing)

        # Provisional score from email text + location only — catches hard rejects (3-beds, £6k+, no sharers, Mar 8+)
        vision = _fallback_text_assessment(listing)
        vision.honest_take = (
            f"{listing.portal.title()} requires browser Human Verification, so photos weren't reviewed automatically. "
            f"Open it in your browser and tap the capture button for a full Vision AI score."
        )
        vision.model_used = "email-metadata-only"
        score = score_listing(listing, enrichment, vision, self.settings)
        score.tier_action = "skip" if score.hard_rejected else "manual_check"
        score.summary_flags.insert(0, "👀 Provisional (no photos)")

        item = ProcessedListing(
            fingerprint=fp,
            listing=listing,
            enrichment=enrichment,
            vision=vision,
            score=score,
            status="skipped" if score.hard_rejected else "manual_check",
        )
        payload = serialize_processed(item)
        self.storage.save_processed_listing(item, payload)
        await self.sheets.upsert(item, self.storage.get_votes(fp))
        return item
