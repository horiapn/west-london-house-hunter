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


def _score_single_hub(walk: Optional[float], hub_quality: float) -> float:
    if walk is None:
        return 7.0
    if walk <= 5.0:
        base = 16.0
    elif walk <= 8.0:
        base = 16.0 - ((walk - 5.0) / 3.0) * 4.0
    elif walk <= 10.0:
        base = 12.0 - ((walk - 8.0) / 2.0) * 4.5
    elif walk <= 12.0:
        base = 7.5 - ((walk - 10.0) / 2.0) * 5.0
    elif walk <= 13.0:
        base = 2.5 * (13.0 - walk)
    else:
        base = 0.0
    quality = _clamp(hub_quality, 0.75, 1.0)
    return round(_clamp(base * quality, 0.0, 16.0), 1)


def _score_walk_and_hub(enrichment: EnrichmentData) -> float:
    """16 pts max: Take the best walk × hub-quality score among the 2 closest stations."""
    primary = _score_single_hub(enrichment.walk_to_hub_minutes, enrichment.nearest_hub_quality)
    if enrichment.walk_to_second_hub_minutes is not None:
        secondary = _score_single_hub(enrichment.walk_to_second_hub_minutes, enrichment.second_hub_quality)
        return max(primary, secondary)
    return primary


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
    """
    15 pts max based on Effective Monthly Cost vs bills-included target band.
    Rewards bargains all the way down to ideal_max - £600 (15.0 -> 11.5 across £600).
    """
    if effective_cost is None:
        return 7.5, None

    beds = listing.bedrooms if listing.bedrooms in (4, 5) else 4
    ideal_max, hard_max = BUDGET_INCL_BILLS.get(beds, (4350, 4600))

    if effective_cost > hard_max + 200:
        return 0.0, f"Over hard budget cap (£{effective_cost:,}/mo eff. vs £{hard_max:,} max)"

    if effective_cost <= ideal_max - 600:
        return 15.0, None
    if effective_cost <= ideal_max:
        # Linear 11.5 -> 15.0 across £600 below ideal so real bargains stand out
        ratio = (ideal_max - effective_cost) / 600.0
        return round(11.5 + 3.5 * ratio, 1), None
    if effective_cost <= hard_max:
        # Ideal -> Gem stretch ceiling: 11.5 -> 4.0
        ratio = (hard_max - effective_cost) / max(1, (hard_max - ideal_max))
        return round(4.0 + 7.5 * ratio, 1), None
    # Slightly over hard_max (within £200 negotiation grace)
    return 1.5, None


def compute_suggested_room_split(
    effective_cost: Optional[int],
    bedrooms: Optional[int],
    has_ensuite: Optional[bool],
) -> dict:
    """
    Compute a fair, transparent monthly per-room split (incl. bills) summing to effective_cost.
    Weights match the group's agreed tiers: Ensuite (+£150 over R2), R2 (+£75 over standard),
    and smallest room (-£50 below standard) rounded cleanly to £5 increments.
    """
    if not effective_cost or bedrooms not in (4, 5):
        return {}

    if has_ensuite is True:
        # Ensuite (+225 over std / +150 over R2), R2 (+75), std (0), smaller room (-50)
        offsets = [225, 75, 0, -50] if bedrooms == 4 else [225, 75, 0, 0, -50]
        labels = ["Ensuite", "Room 2", "Room 3", "Room 4 (Small)"] if bedrooms == 4 else [
            "Ensuite", "Room 2", "Room 3", "Room 4", "Room 5 (Small)"
        ]
    else:
        # No confirmed ensuite (False or None): avoid mislabelling a room as Ensuite
        offsets = [75, 0, 0, -50] if bedrooms == 4 else [75, 0, 0, 0, -50]
        labels = ["Room 1 (Large)", "Room 2", "Room 3", "Room 4 (Small)"] if bedrooms == 4 else [
            "Room 1 (Large)", "Room 2", "Room 3", "Room 4", "Room 5 (Small)"
        ]

    base = (effective_cost - sum(offsets)) / bedrooms
    raw = [int(round((base + off) / 5.0) * 5) for off in offsets]
    # Adjust largest room by remainder so sum matches effective_cost exactly
    diff = effective_cost - sum(raw)
    raw[0] += diff
    return dict(zip(labels, raw))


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
    """8 pts base + noise penalties for fronting loud main roads or rail tracks."""
    pts = 5.5  # normal quiet residential side street
    penalties = 0.0
    reasons: List[str] = []

    if enrichment.quiet_pocket_match and not enrichment.on_loud_main_road:
        pts = 8.0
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
    title_blob = (listing.title or "").lower()

    # Room-only / house-share / partial-let filter (we need the ENTIRE 4-5 bed property)
    room_only_phrases = (
        "room to rent",
        "rooms to rent",
        "double room in",
        "single room in",
        "ensuite room in",
        "en-suite room in",
        "house share",
        "houseshare",
        "flat share",
        "flatshare",
        "per room",
        "rooms available in",
        "room available in",
        "co-living",
        "coliving",
        "bedsit",
    )
    min_whole_house_rent = 2600 if listing.bedrooms == 5 else 2200
    if (
        vision.is_whole_property is False
        or any(p in title_blob for p in room_only_phrases)
        or any(p in text_blob for p in ("per room", "room to rent", "house share", "flatshare", "flat share", "rooms available in", "room available in"))
        or (listing.monthly_rent is not None and listing.monthly_rent < min_whole_house_rent)
    ):
        hard_reject_reasons.append("Room-only / house share (need entire 4–5 bed property)")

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

    # 2. Weighted Categories (sum = 100, 100% housemate-fair)
    # Cat 1: Natural Light & Living Room (18 pts = 9 + 9)
    light_pts = round(_clamp(vision.natural_light_score, 0.0, 1.0) * 9.0, 1)
    if vision.ensuite_natural_light_confirmed is False:
        light_pts = max(0.0, round(light_pts - 2.0, 1))
    living_pts = round(_clamp(vision.living_room_score, 0.0, 1.0) * 9.0, 1)
    light_and_living_pts = round(light_pts + living_pts, 1)

    # Cat 2: Short Walk to Best Stations (16 pts; Imperial shown info-only)
    station_and_commute_pts = _score_walk_and_hub(enrichment)

    # Cat 3: Must-Have Specs & Appliances (18 pts)
    specs_and_appliances_pts = _score_specs_and_appliances(listing, vision)

    # Cat 4: Kitchen, Condition & Bedroom Fairness (16 pts = 6 + 5 + 4 + 1)
    kitchen_pts = round(_clamp(vision.kitchen_quality_score, 0.0, 1.0) * 6.0, 1)
    finish_pts = round(_clamp(vision.finish_condition_score, 0.0, 1.0) * 5.0, 1)
    fairness_pts = round(_clamp(vision.bedroom_fairness_score, 0.0, 1.0) * 4.0, 1)
    garden_pts = 1.0 if vision.has_garden_or_outdoor else 0.0
    kitchen_condition_layout_pts = round(kitchen_pts + finish_pts + fairness_pts + garden_pts, 1)

    # Cat 5 & 6 already computed: price_pts (/15), move_in_pts (/9)

    # Cat 7: Street Quietness & Neighbourhood (8 pts + noise penalties)
    street_pts, noise_penalties, noise_reasons = _score_street_and_neighbourhood(enrichment)

    # 3. Major Penalties
    penalties = noise_penalties + move_in_penalty
    penalty_reasons.extend(noise_reasons)
    if move_in_warn:
        penalty_reasons.append(move_in_warn)
        summary_flags.append("⚠️ Early March (negotiate/bridge)")

    if vision.has_ensuite is False:
        penalties -= 10.0
        penalty_reasons.append("No ensuite bedroom detected (-10)")
        summary_flags.append("❌ No ensuite")
    elif vision.has_ensuite is True:
        summary_flags.append("✅ Ensuite")

    if vision.has_true_living_room is False:
        penalties -= 10.0
        penalty_reasons.append("No true separate living room / converted lounge (-10)")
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

    # 4. Identify top 3 biggest point losses for instant human context (avoiding duplicate category+penalty lines)
    loss_candidates: List[Tuple[float, str]] = []
    if 18.0 - light_and_living_pts >= 2.5 and vision.has_true_living_room is not False:
        loss_candidates.append(
            (18.0 - light_and_living_pts, f"Light & lounge (−{18.0 - light_and_living_pts:.1f})")
        )
    if 16.0 - station_and_commute_pts >= 2.5:
        walk_note = f"{enrichment.walk_to_hub_minutes:.0f}m walk" if enrichment.walk_to_hub_minutes is not None else "unknown walk"
        loss_candidates.append(
            (16.0 - station_and_commute_pts, f"Station walk ({walk_note}: −{16.0 - station_and_commute_pts:.1f})")
        )
    if 18.0 - specs_and_appliances_pts >= 2.5 and vision.has_ensuite is not False:
        loss_candidates.append(
            (18.0 - specs_and_appliances_pts, f"Specs/appliances (−{18.0 - specs_and_appliances_pts:.1f})")
        )
    if 16.0 - kitchen_condition_layout_pts >= 2.5:
        loss_candidates.append(
            (16.0 - kitchen_condition_layout_pts, f"Kitchen/finish/rooms (−{16.0 - kitchen_condition_layout_pts:.1f})")
        )
    if 15.0 - price_pts >= 2.5:
        cost_note = f"£{effective_cost:,} eff." if effective_cost else "unknown"
        loss_candidates.append((15.0 - price_pts, f"Price ({cost_note}: −{15.0 - price_pts:.1f})"))
    if 9.0 - move_in_pts >= 2.5:
        avail_note = listing.available_from.strftime("%d %b") if listing.available_from else (listing.available_raw or "TBC")
        loss_candidates.append((9.0 - move_in_pts, f"Move-in ({avail_note}: −{9.0 - move_in_pts:.1f})"))
    if 8.0 - street_pts >= 2.5 and not (enrichment.on_loud_main_road or enrichment.near_railway_noise):
        loss_candidates.append((8.0 - street_pts, f"Street/area (−{8.0 - street_pts:.1f})"))

    for pr in penalty_reasons:
        import re as _re
        m_pen = _re.search(r"\(-(\d+(?:\.\d+)?)\)", pr)
        mag = float(m_pen.group(1)) if m_pen else 10.0
        # Combine effective category+penalty impact cleanly when sorting
        if "No ensuite" in pr:
            mag += (18.0 - specs_and_appliances_pts)
        elif "No true separate living room" in pr:
            mag += (18.0 - light_and_living_pts)
        elif "Loud main road" in pr:
            mag += (8.0 - street_pts)
        loss_candidates.append((mag, f"Penalty: {pr}"))

    loss_candidates.sort(key=lambda x: x[0], reverse=True)
    biggest_losses = [label for _, label in loss_candidates[:3]]

    room_split = compute_suggested_room_split(effective_cost, listing.bedrooms, vision.has_ensuite)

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
        biggest_losses=biggest_losses,
        suggested_room_split=room_split,
        effective_monthly_cost=effective_cost,
        tier_action=tier_action,
        summary_flags=summary_flags,
    )
