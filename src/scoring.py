from __future__ import annotations

from datetime import date
from typing import List, Optional, Tuple

from .config import (
    BUDGET_INCL_BILLS,
    ESTIMATED_MONTHLY_UTILITIES,
    Settings,
    UNFURNISHED_MONTHLY_ADJUSTMENT,
)
from .models import EnrichmentData, Listing, ScoreBreakdown, VisionAssessment


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def compute_effective_monthly_cost(
    listing: Listing, enrichment: EnrichmentData
) -> Optional[int]:
    if listing.monthly_rent is None:
        return None
    beds = listing.bedrooms if listing.bedrooms in (4, 5) else 4
    utilities = 0 if listing.bills_included else ESTIMATED_MONTHLY_UTILITIES.get(beds, 350)
    council_tax = 0 if listing.bills_included else enrichment.est_council_tax_monthly
    unfurnished_adj = UNFURNISHED_MONTHLY_ADJUSTMENT if listing.furnished_status == "unfurnished" else 0
    return int(round(listing.monthly_rent + utilities + council_tax + unfurnished_adj))


def _score_walk_and_hub(enrichment: EnrichmentData) -> float:
    """14 pts max: Steep pedestrian walk curve × hub line quality."""
    walk = enrichment.walk_to_hub_minutes
    if walk is None:
        return 6.0  # neutral fallback when geocoding fails

    if walk <= 5.0:
        base = 14.0
    elif walk <= 8.0:
        # 5m -> 14, 8m -> 10.5
        base = 14.0 - ((walk - 5.0) / 3.0) * 3.5
    elif walk <= 10.0:
        # 8m -> 10.5, 10m -> 6.5
        base = 10.5 - ((walk - 8.0) / 2.0) * 4.0
    elif walk <= 12.0:
        # 10m -> 6.5, 12m -> 2.0
        base = 6.5 - ((walk - 10.0) / 2.0) * 4.5
    elif walk <= 13.0:
        base = 2.0 * (13.0 - walk)
    else:
        base = 0.0

    quality = _clamp(enrichment.nearest_hub_quality, 0.75, 1.0)
    return round(_clamp(base * quality, 0.0, 14.0), 1)


def _score_imperial_commute(enrichment: EnrichmentData) -> float:
    """6 pts max: Fair weight so Imperial doesn't drown out housemates' priorities."""
    info = enrichment.commutes.get("imperial")
    if not info or info.minutes is None:
        return 3.0
    mins = info.minutes
    if mins <= 25:
        return 6.0
    if mins >= 48:
        return 0.0
    return round(6.0 * (48.0 - mins) / (48.0 - 25.0), 1)


def _score_specs_and_appliances(listing: Listing, vision: VisionAssessment) -> float:
    """18 pts max: Ensuite/baths (8) + Dishwasher (4) + Washer (3) + Dryer (3)."""
    pts = 0.0

    # Ensuite & bathroom ratio (8 pts)
    text_blob = f"{listing.title} {listing.description} {' '.join(listing.key_features)}".lower()
    has_ensuite = vision.has_ensuite
    if has_ensuite is None:
        if any(k in text_blob for k in ("ensuite", "en-suite", "en suite")):
            has_ensuite = True

    if has_ensuite:
        pts += 6.0
        baths = vision.total_bathrooms_detected or listing.bathrooms or 2
        if baths >= 3:
            pts += 2.0
        elif baths >= 2:
            pts += 1.5
        else:
            pts += 0.5
    elif has_ensuite is None:
        pts += 2.5  # uncertain — verify with agent

    # Dishwasher (4 pts)
    has_dw = vision.has_dishwasher
    if has_dw is None and "dishwasher" in text_blob:
        has_dw = True
    if has_dw is True:
        pts += 4.0
    elif has_dw is None:
        pts += 1.5

    # Washing machine (3 pts)
    has_wm = vision.has_washing_machine
    if has_wm is None and any(k in text_blob for k in ("washing machine", "washer", "utility room")):
        has_wm = True
    if has_wm is True:
        pts += 3.0
    elif has_wm is None:
        pts += 1.5

    # Dryer (3 pts separate, 1.5 washer-dryer)
    dryer = vision.dryer_type
    if dryer == "unknown":
        if any(k in text_blob for k in ("tumble dryer", "separate dryer", "condenser dryer")):
            dryer = "separate"
        elif "washer-dryer" in text_blob or "washer/dryer" in text_blob or "washer dryer" in text_blob:
            dryer = "washer_dryer"
    if dryer == "separate":
        pts += 3.0
    elif dryer == "washer_dryer":
        pts += 1.5
    elif dryer == "unknown":
        pts += 0.5

    return round(_clamp(pts, 0.0, 18.0), 1)


def _score_price_value(
    listing: Listing, effective_cost: Optional[int]
) -> Tuple[float, Optional[str]]:
    """11 pts max based on Effective Monthly Cost vs bills-included target band."""
    if effective_cost is None:
        return 5.5, None

    beds = listing.bedrooms if listing.bedrooms in (4, 5) else 4
    ideal_max, hard_max = BUDGET_INCL_BILLS.get(beds, (4300, 4450))

    if effective_cost > hard_max + 200:
        return 0.0, f"Over hard budget cap (£{effective_cost:,}/mo eff. vs £{hard_max:,} max)"

    if effective_cost <= ideal_max - 250:
        return 11.0, None
    if effective_cost <= ideal_max:
        # Linear 9.0 -> 11.0
        ratio = (ideal_max - effective_cost) / 250.0
        return round(9.0 + 2.0 * ratio, 1), None
    if effective_cost <= hard_max:
        # Ideal -> Hard ceiling: 9.0 -> 3.0
        ratio = (hard_max - effective_cost) / max(1, (hard_max - ideal_max))
        return round(3.0 + 6.0 * ratio, 1), None
    # Slightly over hard_max (within £200 grace for negotiation)
    return 1.0, None


def _score_move_in(
    listing: Listing, settings: Settings, today: Optional[date] = None
) -> Tuple[float, float, Optional[str], Optional[str]]:
    """
    9 pts max: Dynamic late-Feb 2027 sweet spot.
    Returns (move_in_pts, extra_penalty, hard_reject_reason, soft_warning_reason).
    Early March (1..grace_days after deadline) is NOT hard-rejected so genuine gems still surface!
    """
    ref_today = today or date.today()
    deadline = settings.move_out_deadline  # e.g. 2027-02-28
    avail = listing.available_from
    raw = (listing.available_raw or "").lower()

    if avail is None:
        if "now" in raw or "immediate" in raw:
            avail = ref_today
        else:
            return 4.5, 0.0, None, None  # Unknown — agent needs confirming

    if avail > deadline:
        days_after = (avail - deadline).days
        if days_after <= settings.move_in_grace_days:
            warn = (
                f"Early March move-in ({avail.isoformat()}, +{days_after}d after deadline — "
                f"ask to bring forward to Feb 27–28 or bridge briefly) (-5)"
            )
            return 1.0, -5.0, None, warn
        return (
            0.0,
            0.0,
            f"Available {avail.isoformat()} ({days_after}d after {deadline.isoformat()} move-out)",
            None,
        )

    days_before = (deadline - avail).days  # 0 on Feb 28, 10 on Feb 18, 18 on Feb 10, 27 on Feb 1
    if days_before <= 10:
        return 9.0, 0.0, None, None
    if days_before <= 18:
        return 6.0, 0.0, None, None
    if days_before <= 27:
        return 3.0, 0.0, None, None
    return 1.5, 0.0, None, None


def _score_street_and_neighbourhood(enrichment: EnrichmentData) -> Tuple[float, float, List[str]]:
    """6 pts base + noise penalties for fronting loud main roads or rail tracks."""
    pts = 4.0  # neutral residential default
    penalties = 0.0
    reasons: List[str] = []

    if enrichment.quiet_pocket_match and not enrichment.on_loud_main_road:
        pts = 6.0
    elif enrichment.on_loud_main_road or enrichment.near_railway_noise:
        pts = 1.0

    if enrichment.on_loud_main_road:
        penalties -= 10.0
        reasons.append(f"Loud main road frontage ({enrichment.noise_details or 'A-road/arterial'}) (-10)")
    if enrichment.near_railway_noise:
        penalties -= 8.0
        reasons.append("Direct railway/viaduct noise exposure (-8)")

    return pts, penalties, reasons


def score_listing(
    listing: Listing,
    enrichment: EnrichmentData,
    vision: VisionAssessment,
    settings: Settings,
    today: Optional[date] = None,
) -> ScoreBreakdown:
    hard_reject_reasons: List[str] = []
    penalty_reasons: List[str] = []
    summary_flags: List[str] = []

    # 1. Hard Gate checks
    text_blob = f"{listing.title} {listing.description} {' '.join(listing.key_features)}".lower()
    if vision.sharer_hmo_status == "no_sharers" or any(
        phrase in text_blob
        for phrase in ("no sharers", "families only", "not suitable for sharers", "family only", "no hmo")
    ):
        hard_reject_reasons.append("No sharers / families only (no HMO)")

    if listing.bedrooms is not None and listing.bedrooms not in (4, 5):
        hard_reject_reasons.append(f"Wrong bedroom count ({listing.bedrooms} beds; need 4 or 5)")

    effective_cost = compute_effective_monthly_cost(listing, enrichment)
    price_pts, budget_reject = _score_price_value(listing, effective_cost)
    if budget_reject:
        hard_reject_reasons.append(budget_reject)

    move_in_pts, move_in_penalty, move_in_reject, move_in_warn = _score_move_in(
        listing, settings, today=today
    )
    if move_in_reject:
        hard_reject_reasons.append(move_in_reject)

    # 2. Weighted Categories (sum = 100)
    # Cat 1: Natural Light & Living Room (22 pts)
    light_pts = round(_clamp(vision.natural_light_score, 0.0, 1.0) * 11.0, 1)
    if vision.ensuite_natural_light_confirmed is False:
        light_pts = max(0.0, round(light_pts - 2.0, 1))
    living_pts = round(_clamp(vision.living_room_score, 0.0, 1.0) * 11.0, 1)
    light_and_living_pts = round(light_pts + living_pts, 1)

    # Cat 2: Short Walk to Best Stations & Commute (20 pts = 14 + 6)
    walk_hub_pts = _score_walk_and_hub(enrichment)
    imperial_pts = _score_imperial_commute(enrichment)
    station_and_commute_pts = round(walk_hub_pts + imperial_pts, 1)

    # Cat 3: Must-Have Specs & Appliances (18 pts)
    specs_and_appliances_pts = _score_specs_and_appliances(listing, vision)

    # Cat 4: Kitchen, Condition & Bedroom Fairness (14 pts = 5 + 5 + 4)
    kitchen_pts = round(_clamp(vision.kitchen_quality_score, 0.0, 1.0) * 5.0, 1)
    finish_pts = round(_clamp(vision.finish_condition_score, 0.0, 1.0) * 5.0, 1)
    fairness_pts = round(_clamp(vision.bedroom_fairness_score, 0.0, 1.0) * 3.0, 1)
    garden_pts = 1.0 if vision.has_garden_or_outdoor else 0.0
    kitchen_condition_layout_pts = round(kitchen_pts + finish_pts + fairness_pts + garden_pts, 1)

    # Cat 5 & 6 already computed: price_pts (/11), move_in_pts (/9)

    # Cat 7: Street Quietness & Neighbourhood (6 pts + noise penalties)
    street_pts, noise_penalties, noise_reasons = _score_street_and_neighbourhood(enrichment)

    # 3. Major Penalties
    penalties = noise_penalties + move_in_penalty
    penalty_reasons.extend(noise_reasons)
    if move_in_warn:
        penalty_reasons.append(move_in_warn)
        summary_flags.append("⚠️ Early March (negotiate/bridge)")

    if vision.has_ensuite is False:
        penalties -= 25.0
        penalty_reasons.append("No ensuite bedroom detected (-25)")
        summary_flags.append("❌ No ensuite")
    elif vision.has_ensuite is True:
        summary_flags.append("✅ Ensuite")

    if vision.has_true_living_room is False:
        penalties -= 20.0
        penalty_reasons.append("No true separate living room / converted lounge (-20)")
        summary_flags.append("❌ No lounge")
    elif vision.has_true_living_room is True:
        summary_flags.append("✅ Separate lounge")

    if vision.has_box_room:
        penalties -= 10.0
        penalty_reasons.append("Tiny box bedroom detected on floorplan (-10)")
        summary_flags.append("⚠️ Box room")

    if vision.has_damp_or_poor_condition:
        penalties -= 12.0
        penalty_reasons.append("Visible damp/mould or poor upkeep (-12)")
        summary_flags.append("⚠️ Condition/damp")

    if vision.has_dishwasher:
        summary_flags.append("✅ Dishwasher")
    if vision.dryer_type == "separate":
        summary_flags.append("✅ Tumble dryer")
    elif vision.dryer_type == "washer_dryer":
        summary_flags.append("🟡 Washer-dryer")
    if enrichment.on_loud_main_road or enrichment.near_railway_noise:
        summary_flags.append("⚠️ Loud main road/rail")
    if listing.furnished_status == "unfurnished":
        summary_flags.append("📦 Unfurnished (+£75/m adj)")

    raw_total = (
        light_and_living_pts
        + station_and_commute_pts
        + specs_and_appliances_pts
        + kitchen_condition_layout_pts
        + price_pts
        + move_in_pts
        + street_pts
        + penalties
    )

    hard_rejected = len(hard_reject_reasons) > 0
    if hard_rejected:
        final_score = int(round(_clamp(min(raw_total, 30.0), 0.0, 30.0)))
    else:
        final_score = int(round(_clamp(raw_total, 0.0, 100.0)))

    if hard_rejected or final_score < settings.digest_threshold:
        tier_action = "skip"
    elif final_score >= settings.instant_alert_threshold:
        tier_action = "instant_alert"
    else:
        tier_action = "digest"

    return ScoreBreakdown(
        total_score=final_score,
        light_and_living_pts=light_and_living_pts,
        station_and_commute_pts=station_and_commute_pts,
        specs_and_appliances_pts=specs_and_appliances_pts,
        kitchen_condition_layout_pts=kitchen_condition_layout_pts,
        price_value_pts=price_pts,
        move_in_pts=move_in_pts,
        street_quietness_pts=street_pts,
        penalties=penalties,
        hard_rejected=hard_rejected,
        hard_reject_reasons=hard_reject_reasons,
        penalty_reasons=penalty_reasons,
        effective_monthly_cost=effective_cost,
        tier_action=tier_action,
        summary_flags=summary_flags,
    )
