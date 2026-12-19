from __future__ import annotations

from datetime import date

from src.config import Settings
from src.email_watcher import extract_listing_urls_from_text
from src.models import CommuteInfo, EnrichmentData, Listing, VisionAssessment
from src.scoring import compute_effective_monthly_cost, score_listing
from src.scraper import extract_search_result_urls, listing_from_email_alert, parse_rent_pcm, parse_uk_date


def _settings() -> Settings:
    return Settings(
        target_move_in_date=date(2027, 2, 22),
        move_out_deadline=date(2027, 2, 28),
        instant_alert_threshold=75,
        digest_threshold=60,
    )


def _great_listing(**overrides) -> Listing:
    base = dict(
        url="https://www.rightmove.co.uk/properties/123456789",
        portal="rightmove",
        external_id="123456789",
        title="4 bedroom terraced house in Brook Green, W6",
        address="Sinclair Gardens, Brook Green, London W14",
        postcode="W14 0AU",
        monthly_rent=3700,
        bills_included=False,
        bedrooms=4,
        bathrooms=2,
        furnished_status="furnished",
        available_from=date(2027, 2, 22),
        description="Bright 4 bed HMO house with ensuite, large living room, dishwasher, washer and tumble dryer.",
    )
    base.update(overrides)
    return Listing(**base)


def _great_enrichment(**overrides) -> EnrichmentData:
    base = dict(
        borough="Hammersmith and Fulham",
        est_council_tax_monthly=165,
        est_utilities_monthly=350,
        nearest_hub_name="Shepherd's Bush",
        nearest_hub_badge="Shepherd's Bush",
        nearest_hub_lines=["Central", "Mildmay Overground"],
        nearest_hub_quality=1.0,
        walk_to_hub_minutes=5.0,
        commutes={
            "imperial": CommuteInfo("imperial", 28, "49"),
            "bushey": CommuteInfo("bushey", 51, "Mildmay -> Lioness"),
            "ko": CommuteInfo("ko", 41, "Central"),
            "los_banditos": CommuteInfo("los_banditos", 16, "316"),
        },
        quiet_pocket_match="Brook Green",
        on_loud_main_road=False,
        near_railway_noise=False,
    )
    base.update(overrides)
    return EnrichmentData(**base)


def _great_vision(**overrides) -> VisionAssessment:
    base = dict(
        natural_light_score=0.9,
        ensuite_natural_light_confirmed=True,
        living_room_score=0.9,
        has_true_living_room=True,
        has_ensuite=True,
        total_bathrooms_detected=2,
        has_dishwasher=True,
        has_washing_machine=True,
        dryer_type="separate",
        kitchen_quality_score=0.85,
        finish_condition_score=0.85,
        bedroom_fairness_score=0.85,
        has_box_room=False,
        has_garden_or_outdoor=True,
        has_damp_or_poor_condition=False,
        sharer_hmo_status="allowed",
    )
    base.update(overrides)
    return VisionAssessment(**base)


def test_unicorn_house_scores_high_and_triggers_instant_alert():
    res = score_listing(_great_listing(), _great_enrichment(), _great_vision(), _settings(), today=date(2027, 1, 15))
    assert not res.hard_rejected
    assert res.total_score >= 88
    assert res.tier_action == "instant_alert"
    # Effective cost: 3700 + 350 utilities + 165 H&F council tax = 4215
    assert res.effective_monthly_cost == 4215


def test_ealing_broadway_fairness_no_double_penalty():
    # Bright, quiet, well-priced Ealing Broadway house right by the station should easily clear 80+
    ealing_enrich = _great_enrichment(
        borough="Ealing",
        est_council_tax_monthly=235,
        nearest_hub_name="Ealing Broadway",
        nearest_hub_badge="Ealing Broadway",
        nearest_hub_lines=["Elizabeth", "Central", "District"],
        nearest_hub_quality=1.0,
        walk_to_hub_minutes=4.0,
        commutes={"imperial": CommuteInfo("imperial", 40, "District")},
        quiet_pocket_match="Haven Green",
    )
    res = score_listing(
        _great_listing(monthly_rent=3650), ealing_enrich, _great_vision(), _settings(), today=date(2027, 1, 15)
    )
    assert res.total_score >= 82
    assert res.tier_action == "instant_alert"


def test_far_walk_from_station_takes_big_hit():
    close = score_listing(_great_listing(), _great_enrichment(walk_to_hub_minutes=4.0), _great_vision(), _settings())
    far = score_listing(_great_listing(), _great_enrichment(walk_to_hub_minutes=14.0), _great_vision(), _settings())
    assert close.station_and_commute_pts - far.station_and_commute_pts >= 15.5


def test_unfurnished_cheaper_house_beats_pricier_furnished():
    furn_cost = compute_effective_monthly_cost(
        _great_listing(monthly_rent=3800, furnished_status="furnished"), _great_enrichment()
    )
    unfurn_cost = compute_effective_monthly_cost(
        _great_listing(monthly_rent=3600, furnished_status="unfurnished"), _great_enrichment()
    )
    assert unfurn_cost == furn_cost - 125  # £200 cheaper - £75 amortised adjustment


def test_hard_reject_no_sharers_and_late_march_move_in():
    no_sharers = score_listing(
        _great_listing(description="Strictly families only, no sharers."),
        _great_enrichment(),
        _great_vision(sharer_hmo_status="no_sharers"),
        _settings(),
    )
    assert no_sharers.hard_rejected
    assert no_sharers.total_score <= 30
    assert no_sharers.tier_action == "skip"

    # Early March (within 7-day grace window): genuine gem still alerts with warning!
    early_march_gem = score_listing(
        _great_listing(available_from=date(2027, 3, 3)),
        _great_enrichment(),
        _great_vision(),
        _settings(),
    )
    assert not early_march_gem.hard_rejected
    assert early_march_gem.total_score >= 75
    assert early_march_gem.tier_action == "instant_alert"
    assert any("Early March" in f for f in early_march_gem.summary_flags)

    # March 12 (beyond 7-day grace window): hard reject
    mid_march = score_listing(
        _great_listing(available_from=date(2027, 3, 12)),
        _great_enrichment(),
        _great_vision(),
        _settings(),
    )
    assert mid_march.hard_rejected
    assert mid_march.tier_action == "skip"


def test_hard_reject_room_only_house_share():
    room_only = score_listing(
        _great_listing(title="Double room in 4 bed house share, W6", monthly_rent=1050),
        _great_enrichment(),
        _great_vision(is_whole_property=False),
        _settings(),
    )
    assert room_only.hard_rejected
    assert room_only.total_score <= 30
    assert room_only.tier_action == "skip"
    assert any("Room-only" in r for r in room_only.hard_reject_reasons)


def test_loud_main_road_and_converted_lounge_penalties():
    noisy = score_listing(
        _great_listing(),
        _great_enrichment(on_loud_main_road=True, noise_details="Uxbridge Road", quiet_pocket_match=None),
        _great_vision(has_true_living_room=False, living_room_score=0.1),
        _settings(),
    )
    assert noisy.penalties <= -30
    assert noisy.total_score < 60
    assert noisy.tier_action == "skip"


def test_parsers_helpers():
    assert parse_rent_pcm("£3,750 pcm") == 3750
    assert parse_rent_pcm("£850 pw") == round(850 * 52 / 12)
    assert parse_uk_date("22nd February 2027") == date(2027, 2, 22)
    assert parse_uk_date("18/02/2027") == date(2027, 2, 18)

    urls = extract_listing_urls_from_text(
        "Check https://www.rightmove.co.uk/properties/154321987#/?channel=RES_LET and "
        "https://www.openrent.co.uk/property-to-rent/london/4-bed-house-w6/2233445"
    )
    assert len(urls) == 2

    rm_html = '<a href="/properties/155551111#/?channel=RES_LET">A</a><a href="/properties/155552222">B</a>'
    rm_urls = extract_search_result_urls("https://www.rightmove.co.uk/property-to-rent/find.html", rm_html)
    assert rm_urls == [
        "https://www.rightmove.co.uk/properties/155551111",
        "https://www.rightmove.co.uk/properties/155552222",
    ]

    or_html = '<a href="/property-to-rent/london/4-bed-house-w6/2233445">House</a>'
    or_urls = extract_search_result_urls("https://www.openrent.co.uk/properties-to-rent/london", or_html)
    assert or_urls == ["https://www.openrent.co.uk/property-to-rent/london/4-bed-house-w6/2233445"]

    stub = listing_from_email_alert(
        "https://www.openrent.co.uk/property-to-rent/london/4-bed-flat-devonport-road-w12/3071288",
        subject="New 4 bed flat on Devonport Road, W12 — £3,850 pcm",
        snippet="Available 20 Feb 2027, unfurnished, ensuite.",
    )
    assert stub.bedrooms == 4
    assert stub.monthly_rent == 3850
    assert stub.postcode == "W12"
    assert stub.furnished_status == "unfurnished"
