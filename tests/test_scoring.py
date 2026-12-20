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
    assert noisy.penalties <= -20
    assert noisy.total_score < 65
    assert noisy.tier_action != "instant_alert"


def test_unknown_ensuite_split_and_cross_portal_fingerprints():
    from src.scoring import compute_suggested_room_split
    from src.storage import compute_fingerprint

    split_unknown = compute_suggested_room_split(4350, 4, has_ensuite=None)
    assert "Ensuite" not in split_unknown
    assert sum(split_unknown.values()) == 4350

    # Same house formatted differently across Rightmove/Zoopla/OpenRent must match!
    fp_a = compute_fingerprint(_great_listing(address="Sinclair Gardens, London W14", postcode="W14 0AU"))
    fp_b = compute_fingerprint(_great_listing(address="Sinclair Gardens, Brook Green, London W14 0AU", postcode="W14 0AU"))
    fp_c = compute_fingerprint(_great_listing(address="12 Sinclair Gdns, W14", postcode="W14"))
    fp_d = compute_fingerprint(_great_listing(address="Flat 2, 12 Sinclair Gardens, W14", postcode="W14"))
    assert fp_a == fp_b == fp_c == fp_d

    # Different street types & "St Peters" vs "Peters Rd" must stay distinct!
    assert compute_fingerprint(_great_listing(address="Askew Road, W12", postcode="W12 9BA")) != compute_fingerprint(
        _great_listing(address="Askew Crescent, W12", postcode="W12 9DP")
    )
    assert compute_fingerprint(_great_listing(address="St Peters Square, W6", postcode="W6 9AB")) != compute_fingerprint(
        _great_listing(address="Peters Rd, W6", postcode="W6 9AB")
    )
    assert compute_fingerprint(_great_listing(address="Masbro Road, London W14", postcode="W14 0LR")) != fp_a


def test_email_retry_exponential_backoff(tmp_path):
    from src.storage import Storage

    st = Storage(str(tmp_path / "test.db"))
    assert st.should_retry_email_now("uid-1") is True
    attempts, expired = st.record_email_retry("uid-1", max_hours=6.0)
    assert attempts == 1
    assert expired is False
    # Backoff window (2 min) should defer immediate retry on the next 60s poll
    assert st.should_retry_email_now("uid-1") is False


def test_generic_parser_lazy_images_srcset_cdn_and_floorplan():
    from src.scraper import ListingScraper

    html = """
    <html><body>
      <h1>4 bedroom terraced house in Brook Green, W14 0AU</h1>
      <p>£3,800 pcm · 2 bathrooms · Available 20 February 2027</p>
      <img src="data:image/gif;base64,R0lGODlhAQAB" data-src="https://images.onthemarket.com/properties/1234567/img1" alt="Lounge" />
      <img srcset="https://images.onthemarket.com/properties/1234567/a.jpg 354w, https://images.onthemarket.com/properties/1234567/a_hi.jpg 1024w" alt="Kitchen" />
      <img src="https://images.onthemarket.com/properties/1234567/hash_xflpx_room.jpg" alt="Bedroom 1" />
      <img src="https://images.onthemarket.com/properties/1234567/FLP_01.png" alt="Property Floorplan" />
      <img src="https://images.onthemarket.com/properties/9999999/other_house.jpg" alt="Similar property" />
      <img src="https://example.com/static/logo.png" alt="Logo" />
    </body></html>
    """
    listing = ListingScraper().parse_html("https://www.onthemarket.com/details/1234567/", html)
    assert listing.monthly_rent == 3800
    assert listing.bedrooms == 4
    assert "https://images.onthemarket.com/properties/1234567/img1" in listing.photo_urls
    assert "https://images.onthemarket.com/properties/1234567/a_hi.jpg" in listing.photo_urls
    # Random hash containing 'flp' must stay a normal photo, not a floorplan
    assert "https://images.onthemarket.com/properties/1234567/hash_xflpx_room.jpg" in listing.photo_urls
    # Similar-property thumbnail from another ID (9999999) must be filtered out
    assert all("9999999" not in u for u in listing.photo_urls)
    assert listing.floorplan_urls == ["https://images.onthemarket.com/properties/1234567/FLP_01.png"]
    assert all("logo" not in u for u in listing.photo_urls)


def test_vision_selected_photo_indices_resolution():
    from src.vision_llm import VisionReviewer

    rev = VisionReviewer(_settings())
    urls = [f"https://cdn.example.com/p{i}.jpg" for i in range(10)]
    va = rev._parse_json(
        {"selected_photo_indices": ["0", 4, "2", 4, 99, -1, True, "bad", 7, 8]},
        model_used="test",
        attached_urls=urls,
    )
    assert va.selected_photo_urls == [
        "https://cdn.example.com/p0.jpg",
        "https://cdn.example.com/p4.jpg",
        "https://cdn.example.com/p2.jpg",
        "https://cdn.example.com/p7.jpg",
        "https://cdn.example.com/p8.jpg",
    ]

    # Structured selected_photos deduplicates duplicate room labels cleanly
    va2 = rev._parse_json(
        {
            "selected_photos": [
                {"index": 0, "room": "Floorplan"},
                {"index": "2", "room": "Kitchen"},
                {"index": 3, "room": "kitchen"},  # duplicate angle of same room -> dropped!
                {"index": 5, "room": "Bedroom 1"},
            ]
        },
        model_used="test",
        attached_urls=urls,
    )
    assert va2.selected_photo_urls == [
        "https://cdn.example.com/p0.jpg",
        "https://cdn.example.com/p2.jpg",
        "https://cdn.example.com/p5.jpg",
    ]
    assert va2.selected_photo_labels == ["Floorplan", "Kitchen", "Bedroom 1"]


def test_top_two_hubs_and_telegram_card_display():
    from src.enrichment import find_top_two_hubs
    from src.models import ProcessedListing
    from src.telegram_bot import format_alert_html

    # Brook Green coordinates (between Shepherd's Bush, Olympia, Hammersmith & Goldhawk Road)
    (h1, w1), (h2, w2) = find_top_two_hubs(51.4985, -0.2180)
    assert h1.name != h2.name
    assert w1 <= w2

    e = _great_enrichment(
        nearest_hub_name="Shepherd's Bush",
        nearest_hub_lines=["Central", "Mildmay Overground"],
        walk_to_hub_minutes=6.0,
        second_hub_name="Hammersmith",
        second_hub_lines=["District", "Piccadilly", "H&C", "Circle"],
        walk_to_second_hub_minutes=8.0,
    )
    l = _great_listing()
    v = _great_vision()
    sc = score_listing(l, e, v, _settings())
    card = format_alert_html(ProcessedListing("fp123", l, e, v, sc))
    assert "6m</b> to Shepherd" in card
    assert "8m</b> to Hammersmith" in card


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


def test_date_parser_skips_non_month_words():
    assert parse_uk_date("4 bedroom house, available from 20th February 2027") == date(2027, 2, 20)
    assert parse_uk_date("2 may be negotiable, available 1st March 2027") == date(2027, 3, 1)


def test_multi_listing_email_gets_per_listing_snippets():
    from src.email_watcher import per_listing_snippets

    html = (
        '<table><tr><td><a href="https://www.zoopla.co.uk/to-rent/details/111/?utm=x">pic</a>'
        "<p>4 bed terraced house</p><p>£4,200 pcm</p><p>Brackenbury Road, W6</p></td></tr>"
        '<tr><td><a href="https://www.zoopla.co.uk/to-rent/details/222/">5 bed semi</a>'
        "<p>£5,900 pcm</p><p>Acton W3</p></td></tr></table>"
    )
    urls = extract_listing_urls_from_text(html)
    snips = per_listing_snippets(html, urls)
    second = listing_from_email_alert(
        urls[1], subject="2 new properties match your search", snippet=snips[urls[1]]
    )
    assert second.monthly_rent == 5900
    assert second.bedrooms == 5
    assert second.postcode == "W3"
    assert "semi" in second.title


def test_bargain_price_curve_and_room_split_and_biggest_losses():
    # £3,750 eff (~£3,235 listed in H&F) should beat £4,250 eff clearly
    bargain = score_listing(
        _great_listing(monthly_rent=3235), _great_enrichment(), _great_vision(), _settings()
    )
    ideal = score_listing(
        _great_listing(monthly_rent=3735), _great_enrichment(), _great_vision(), _settings()
    )
    assert bargain.price_value_pts == 15.0
    assert bargain.price_value_pts > ideal.price_value_pts + 2.0

    # Suggested room split should sum exactly to effective_monthly_cost
    assert sum(ideal.suggested_room_split.values()) == ideal.effective_monthly_cost
    assert ideal.suggested_room_split["Ensuite"] > ideal.suggested_room_split["Room 2"]

    # Biggest point losses surfaces clear top deficits
    weak = score_listing(
        _great_listing(monthly_rent=4050, available_from=date(2027, 2, 3)),
        _great_enrichment(walk_to_hub_minutes=12.0),
        _great_vision(has_ensuite=False),
        _settings(),
    )
    assert len(weak.biggest_losses) == 3
    assert any("Station walk" in x or "No ensuite" in x for x in weak.biggest_losses)


def test_street_address_only_avoids_station_title_false_positive():
    from src.enrichment import _street_address_only

    cleaned = _street_address_only("Sinclair Road, moments from Goldhawk Road station, W14")
    assert "goldhawk road" not in cleaned
    assert "sinclair road" in cleaned


def test_ingest_endpoint_requires_secret_and_listing_url():
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    from src.main import start_health_server

    class FakeItem:
        class score:
            total_score = 81
            hard_rejected = False

    class FakePipeline:
        async def process_captured_html(self, url, html):
            return FakeItem()

    async def run():
        runner = await start_health_server(0, FakePipeline(), None, "s3cret")
        client = TestClient(TestServer(runner.app))
        await client.start_server()
        try:
            r = await client.post(
                "/ingest",
                json={"url": "https://www.zoopla.co.uk/to-rent/details/1234567", "html": "<html/>"},
            )
            assert r.status == 401
            r = await client.post(
                "/ingest",
                headers={"X-Ingest-Secret": "s3cret"},
                json={"url": "https://www.zoopla.co.uk/search", "html": "x"},
            )
            assert r.status == 400
            r = await client.post(
                "/ingest",
                headers={"X-Ingest-Secret": "s3cret"},
                json={"url": "https://www.openrent.co.uk/property-to-rent/london/4-bed-w12/3071288", "html": "<html/>"},
            )
            assert r.status == 200 and (await r.json())["score"] == 81
        finally:
            await client.close()
            await runner.cleanup()

    asyncio.run(run())


def test_vision_image_resize_and_dedup():
    import base64
    import io
    from PIL import Image, ImageDraw
    from src.vision_llm import _deduplicate_images, _prepare_image

    def make_patterned_jpeg(size, style, quality=92):
        im = Image.new("RGB", size, (240, 240, 240))
        draw = ImageDraw.Draw(im)
        w, h = size
        if style == "room_a":
            draw.rectangle([0, 0, w // 2, h], fill=(30, 80, 160))
            draw.rectangle([w // 2, h // 2, w, h], fill=(220, 170, 50))
            draw.ellipse([w // 4, h // 4, 3 * w // 4, 3 * h // 4], fill=(180, 40, 60))
        else:
            draw.rectangle([0, 0, w, h // 3], fill=(20, 140, 70))
            draw.polygon([(0, h), (w // 2, h // 4), (w, h)], fill=(40, 40, 50))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()

    # 1. Oversized photo shrinks to <= 1280px; oversized floorplan shrinks to <= 1600px
    big_photo = make_patterned_jpeg((2400, 1800), "room_a", quality=95)
    mime_p, b64_p, h_p = _prepare_image(big_photo, "image/jpeg", is_floorplan=False)
    assert mime_p == "image/jpeg"
    with Image.open(io.BytesIO(base64.b64decode(b64_p))) as out_p:
        assert max(out_p.size) == 1280

    big_fp = make_patterned_jpeg((2400, 1800), "room_b", quality=95)
    mime_fp, b64_fp, h_fp = _prepare_image(big_fp, "image/jpeg", is_floorplan=True)
    assert mime_fp == "image/jpeg"
    with Image.open(io.BytesIO(base64.b64decode(b64_fp))) as out_fp:
        assert max(out_fp.size) == 1600

    # 2. Re-compressed / resized copy of room_a is dropped by perceptual dedup; room_b is kept
    recompressed_a = make_patterned_jpeg((1024, 768), "room_a", quality=60)
    _, b64_a2, h_a2 = _prepare_image(recompressed_a, "image/jpeg", is_floorplan=False)
    deduped = _deduplicate_images([
        ("https://cdn.example.com/a1.jpg", mime_p, b64_p, h_p),
        ("https://cdn.example.com/a2.jpg", "image/jpeg", b64_a2, h_a2),
        ("https://cdn.example.com/b1.jpg", mime_fp, b64_fp, h_fp),
    ])
    assert [u for u, _, _ in deduped] == [
        "https://cdn.example.com/a1.jpg",
        "https://cdn.example.com/b1.jpg",
    ]
