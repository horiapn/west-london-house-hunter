from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
from typing import Dict, List, Optional, Tuple
import httpx
from PIL import Image, ImageOps

from .config import Settings
from .models import Listing, VisionAssessment

logger = logging.getLogger(__name__)

VISION_SYSTEM_PROMPT = """You are a grounded, observant London rental property inspector helping 4 housemates evaluate 4- or 5-bedroom houses in West London.

Important household context: One housemate is completely happy taking a smaller bedroom (at a lower rent share), as long as it is still a liveable room and not an unusable cupboard. Do NOT treat a normal smaller 4th/5th bedroom as a flaw or complain about someone "getting stuck with the smallest room" in your honest_take or ask_agent_questions. Only flag a room if it is genuinely an unusable tiny box room (< 6.5 sqm) or if MULTIPLE bedrooms are cramped.

Inspect ALL provided listing photos, floorplans, and listing text carefully. Do NOT fall for estate agent marketing fluff or HDR photo brightening tricks.

Evaluate strictly against these criteria and return ONLY a valid JSON object matching this exact schema:
{
  "natural_light_score": float (0.0 to 1.0 — judge window sizes, real daylight, avoid basement gloom; pay special attention to daylight in the ensuite bedroom/bathroom),
  "ensuite_natural_light_confirmed": true | false | null (true if ensuite bedroom/bath visibly has a real window/good light, false if dark/windowless/basement, null if not shown),
  "living_room_score": float (0.0 to 1.0 — genuine communal living/lounge space comfortably fitting a sofa for 4-5 people + dining space, airy vibe. BOTH a separate reception room AND a spacious open-plan kitchen/dining/living room with a proper lounge area & full sofa count as a real living room! Score <= 0.2 ONLY if the lounge was converted into a bedroom or there is no real lounge area, e.g. just a tiny galley kitchen or a 2-seater crammed into a corridor),
  "has_true_living_room": true | false | null (true for EITHER a separate living room OR a spacious open-plan kitchen/living/dining room with proper sofa seating for 4-5; false ONLY when there is no real communal lounge area),
  "has_ensuite": true | false | null (check both text and floorplan/photos),
  "total_bathrooms_detected": integer | null,
  "has_dishwasher": true | false | null (check text AND look at kitchen cabinets/appliances in photos),
  "has_washing_machine": true | false | null,
  "dryer_type": "separate" | "washer_dryer" | "none" | "unknown",
  "kitchen_quality_score": float (0.0 to 1.0 — real counter/prep space, fridge/freezer capacity for 4-5 sharers, modern upkeep),
  "finish_condition_score": float (0.0 to 1.0 — ensuite/bathroom tile & shower quality, fresh vs tired 1990s landlord flip),
  "bedroom_fairness_score": float (0.0 to 1.0 — check floorplan room dimensions; score 0.8-1.0 if 3+ bedrooms are decent doubles and the smallest bedroom is still liveable — one normal smaller bedroom is totally fine for this group; score low only if multiple rooms are tiny or one is an unusable cupboard),
  "has_box_room": true | false (true ONLY if a bedroom is genuinely unusable / < 6.5 sqm cupboard — NOT for a normal smaller single/small-double room),
  "has_garden_or_outdoor": true | false,
  "has_damp_or_poor_condition": true | false (true if visible mould, condensation, peeling paint, or grim condition),
  "is_whole_property": true | false (false if this is only renting 1-2 individual rooms in a house share / flatshare / student hall rather than the entire 4-5 bed property),
  "sharer_hmo_status": "allowed" | "no_sharers" | "unknown" ("no_sharers" if text says families only / no sharers / not HMO compliant),
  "honest_take": string (clear, warm, grounded 2-3 sentence assessment written like a thoughtful, observant friend helping a mixed group of 4 housemates — honest about real pros and trade-offs, natural personal tone, never slangy or 'laddy' and never addressing the group as 'lads'; do NOT worry about one room being smaller unless it is an unusable box room),
  "ask_agent_questions": [string, ...] (2-3 sharp practical questions based on what's missing or ambiguous, e.g. missing dryer photo, confirm HMO licence, unclear ensuite — do not nitpick a normal smaller bedroom),
  "red_flags": [string, ...],
  "evidence_notes": [string, ...] (short bullets citing what you actually saw in photos/floorplan),
  "selected_photos": [{"index": integer, "room": string}, ...] (pick STRICTLY ONE best wide-angle photo per distinct room — NEVER two different angles of the same room! Check furniture, windows, tiles, and layout carefully so you do not pick the same bedroom, bathroom, kitchen, or lounge twice. Order: 1. "Floorplan", 2. "Living / Dining", 3. "Kitchen", 4. "Bedroom 1", "Bedroom 2", ... (one photo per distinct bedroom), 5. "Ensuite", "Bathroom 1", "Bathroom 2" (one photo per distinct bathroom), 6. "Garden" if present. Max 14 entries. Skip hallways, side alleys, exterior/street/park filler, and close-ups)
}
"""


MAX_PHOTO_DIM = 1280
MAX_FLOORPLAN_DIM = 1600
DHASH_DUPLICATE_THRESHOLD = 6


def _compute_dhash(img: Image.Image) -> int:
    """64-bit difference hash for detecting exact or near-identical re-uploaded photos."""
    gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(gray.getdata())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def _hamming_distance(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def _prepare_image(
    raw: bytes, mime: str, is_floorplan: bool = False
) -> Tuple[str, str, Optional[int]]:
    """
    Compute a perceptual dHash and downscale oversized images (1280px photos, 1600px floorplans)
    so 40 photos comfortably fit inside the 16 MB inline budget without bloating already-small JPEGs.
    """
    max_dim = MAX_FLOORPLAN_DIM if is_floorplan else MAX_PHOTO_DIM
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            im = ImageOps.exif_transpose(opened)
            img_hash = _compute_dhash(im)
            w, h = im.size
            needs_resize = max(w, h) > max_dim
            if needs_resize or len(raw) > 350_000:
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    rgb = bg
                else:
                    rgb = im.convert("RGB")
                if needs_resize:
                    rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=82, optimize=True)
                encoded = buf.getvalue()
                if needs_resize or len(encoded) < len(raw):
                    return "image/jpeg", base64.b64encode(encoded).decode("ascii"), img_hash
            return mime, base64.b64encode(raw).decode("ascii"), img_hash
    except Exception as exc:
        logger.debug("Pillow decode skipped (%s) — keeping original bytes", exc)
        return mime, base64.b64encode(raw).decode("ascii"), None


def _deduplicate_images(
    images: List[Tuple[str, str, str, Optional[int]]],
    threshold: int = DHASH_DUPLICATE_THRESHOLD,
) -> List[Tuple[str, str, str]]:
    """Drop near-identical re-uploaded photos before Gemini sees them."""
    kept: List[Tuple[str, str, str]] = []
    seen_hashes: List[int] = []
    dropped = 0
    for url, mime, b64, img_hash in images:
        if img_hash is not None and any(
            _hamming_distance(img_hash, prev) <= threshold for prev in seen_hashes
        ):
            dropped += 1
            continue
        if img_hash is not None:
            seen_hashes.append(img_hash)
        kept.append((url, mime, b64))
    if dropped:
        logger.info("Dropped %d near-identical duplicate photo(s) before Vision review.", dropped)
    return kept


async def _fetch_image_bytes(
    client: httpx.AsyncClient, url: str
) -> Optional[Tuple[str, bytes]]:
    try:
        resp = await client.get(url, timeout=12.0, follow_redirects=True)
        if resp.status_code != 200:
            logger.debug("Skipped image (HTTP %s): %s", resp.status_code, url[:80])
            return None
        if len(resp.content) > 8_000_000:
            logger.debug("Skipped oversized image (%d bytes): %s", len(resp.content), url[:80])
            return None
        ctype = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip().lower()
        if not ctype.startswith("image/"):
            return None
        return ctype, resp.content
    except Exception as exc:
        logger.debug("Image download failed (%s): %s", exc, url[:80])
        return None


def _fallback_text_assessment(listing: Listing) -> VisionAssessment:
    """Safe deterministic fallback when GEMINI_API_KEY is unset or API fails."""
    blob = f"{listing.title} {listing.description} {' '.join(listing.key_features)}".lower()
    has_ensuite = True if any(k in blob for k in ("ensuite", "en-suite", "en suite")) else None
    has_dw = True if "dishwasher" in blob else None
    has_wm = True if any(k in blob for k in ("washing machine", "washer", "utility")) else None
    dryer = "unknown"
    if any(k in blob for k in ("tumble dryer", "separate dryer")):
        dryer = "separate"
    elif any(k in blob for k in ("washer-dryer", "washer/dryer", "washer dryer")):
        dryer = "washer_dryer"
    sharer = "unknown"
    if any(k in blob for k in ("no sharers", "families only", "family only")):
        sharer = "no_sharers"
    elif any(k in blob for k in ("hmo", "sharers welcome", "students welcome")):
        sharer = "allowed"

    return VisionAssessment(
        natural_light_score=0.55,
        living_room_score=0.6 if any(k in blob for k in ("living room", "reception", "lounge")) else 0.45,
        has_true_living_room=True if any(k in blob for k in ("living room", "reception", "lounge")) else None,
        has_ensuite=has_ensuite,
        total_bathrooms_detected=listing.bathrooms,
        has_dishwasher=has_dw,
        has_washing_machine=has_wm,
        dryer_type=dryer,
        kitchen_quality_score=0.55,
        finish_condition_score=0.55,
        bedroom_fairness_score=0.55,
        has_garden_or_outdoor=any(k in blob for k in ("garden", "patio", "terrace", "balcony")),
        sharer_hmo_status=sharer,
        honest_take="Vision AI unavailable (check GEMINI_API_KEY) — scored using listing text and objective data only.",
        ask_agent_questions=[
            "Confirm HMO licence for 4-5 unrelated sharers.",
            "Confirm ensuite bathroom, dishwasher, and tumble dryer.",
            "Confirm exact earliest/latest move-in date in late February.",
        ],
        model_used="fallback-text-only",
    )


class VisionReviewer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def review(self, listing: Listing) -> VisionAssessment:
        if not self.settings.gemini_api_key:
            logger.warning("GEMINI_API_KEY not set — using text-only fallback assessment.")
            return _fallback_text_assessment(listing)

        # Always include floorplans first, then all listing photos up to max_photos_for_vision
        image_urls: List[str] = []
        for u in listing.floorplan_urls[:4]:
            if u not in image_urls:
                image_urls.append(u)
        for u in listing.photo_urls:
            if len(image_urls) >= self.settings.max_photos_for_vision:
                break
            if u not in image_urls:
                image_urls.append(u)

        floorplan_set = set(listing.floorplan_urls)
        async with httpx.AsyncClient(
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
        ) as client:
            fetched = await asyncio.gather(*[_fetch_image_bytes(client, u) for u in image_urls])
            # Shrink oversized images (1280px photos / 1600px floorplans) & drop near-identical re-uploads
            prepared: List[Tuple[str, str, str, Optional[int]]] = []
            for u, item in zip(image_urls, fetched):
                if item is None:
                    continue
                raw_mime, raw_bytes = item
                mime, b64, img_hash = _prepare_image(raw_bytes, raw_mime, is_floorplan=(u in floorplan_set))
                prepared.append((u, mime, b64, img_hash))
            images = _deduplicate_images(prepared)

            # Keep total inline base64 payload strictly under 16 MB (always allowing at least 1 image)
            max_total_b64_bytes = 16 * 1024 * 1024
            used_b64 = 0
            image_parts: List[Dict] = []
            attached_urls: List[str] = []
            for orig_url, mime, b64 in images:
                if used_b64 + len(b64) > max_total_b64_bytes and attached_urls:
                    logger.info(
                        "Reached 16 MB inline image budget after %d/%d photos — skipping remaining.",
                        len(attached_urls),
                        len(images),
                    )
                    break
                idx = len(attached_urls)
                fp_note = " (FLOORPLAN)" if orig_url in floorplan_set else ""
                image_parts.append({"text": f"--- START PHOTO {idx}{fp_note} ---"})
                image_parts.append({"inline_data": {"mime_type": mime, "data": b64}})
                image_parts.append({"text": f"--- END PHOTO {idx} ---"})
                attached_urls.append(orig_url)
                used_b64 += len(b64)

            listing_summary = (
                f"Title: {listing.title}\n"
                f"Address: {listing.address}\n"
                f"Postcode: {listing.postcode or 'Unknown'}\n"
                f"Rent: £{listing.monthly_rent or 'Unknown'}/month (bills_included={listing.bills_included})\n"
                f"Bedrooms: {listing.bedrooms or 'Unknown'} | Bathrooms: {listing.bathrooms or 'Unknown'}\n"
                f"Furnished: {listing.furnished_status}\n"
                f"Available: {listing.available_raw or listing.available_from or 'Unknown'}\n"
                f"Key Features: {', '.join(listing.key_features) or 'None listed'}\n"
                f"Description:\n{listing.description[:4000]}\n"
                f"Images attached: {len(attached_urls)} "
                f"(wrapped in --- START PHOTO 0 --- .. --- START PHOTO {max(0, len(attached_urls) - 1)} ---, floorplans first)."
            )

            parts: List[Dict] = [{"text": listing_summary}] + image_parts

            payload = {
                "system_instruction": {"parts": [{"text": VISION_SYSTEM_PROMPT}]},
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {
                    "temperature": 0.0,
                    "responseMimeType": "application/json",
                },
            }

            # Try primary model, then retry/fall back cleanly on transient 503/429 spikes
            candidate_models = [self.settings.gemini_model]
            for fb in (
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-3-flash-preview",
                "gemini-flash-latest",
            ):
                if fb not in candidate_models:
                    candidate_models.append(fb)

            for attempt_idx, model_name in enumerate(candidate_models):
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model_name}:generateContent"
                )
                try:
                    resp = await client.post(
                        url,
                        params={"key": self.settings.gemini_api_key},
                        json=payload,
                        timeout=60.0,
                    )
                    if resp.status_code == 200:
                        body = resp.json()
                        raw_text = body["candidates"][0]["content"]["parts"][0]["text"]
                        parsed = json.loads(raw_text)
                        return self._parse_json(parsed, model_used=model_name, attached_urls=attached_urls)
                    if resp.status_code in (429, 500, 503):
                        logger.warning(
                            "Gemini %s transient HTTP %s — trying fallback...",
                            model_name,
                            resp.status_code,
                        )
                        await asyncio.sleep(1.5 * (attempt_idx + 1))
                        continue
                    logger.error("Gemini API error %s (%s): %s", resp.status_code, model_name, resp.text[:300])
                except Exception as exc:
                    logger.warning("Gemini Vision call failed on %s: %s", model_name, exc)

            return _fallback_text_assessment(listing)

    def _parse_json(
        self,
        d: Dict,
        model_used: Optional[str] = None,
        attached_urls: Optional[List[str]] = None,
    ) -> VisionAssessment:
        selected_urls: List[str] = []
        selected_labels: List[str] = []
        if attached_urls:
            seen_idx = set()
            seen_rooms = set()
            raw_objs = d.get("selected_photos") or []
            if raw_objs:
                for entry in raw_objs:
                    if not isinstance(entry, dict):
                        continue
                    raw_idx = entry.get("index")
                    if isinstance(raw_idx, bool):
                        continue
                    try:
                        idx = int(raw_idx)
                    except (TypeError, ValueError):
                        continue
                    room = str(entry.get("room") or "").strip()[:40]
                    room_key = " ".join(room.lower().split())
                    if 0 <= idx < len(attached_urls) and idx not in seen_idx:
                        if room_key and room_key in seen_rooms:
                            continue  # hard dedup: strictly 1 photo per distinct room label
                        seen_idx.add(idx)
                        if room_key:
                            seen_rooms.add(room_key)
                        selected_urls.append(attached_urls[idx])
                        selected_labels.append(room)
                    if len(selected_urls) >= 14:
                        break
            else:
                # Backwards-compatible fallback if model returns selected_photo_indices
                for raw_idx in d.get("selected_photo_indices") or []:
                    if isinstance(raw_idx, bool):
                        continue
                    try:
                        idx = int(raw_idx)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= idx < len(attached_urls) and idx not in seen_idx:
                        seen_idx.add(idx)
                        selected_urls.append(attached_urls[idx])
                        selected_labels.append("")
                    if len(selected_urls) >= 14:
                        break

        return VisionAssessment(
            natural_light_score=float(d.get("natural_light_score", 0.5)),
            ensuite_natural_light_confirmed=d.get("ensuite_natural_light_confirmed"),
            living_room_score=float(d.get("living_room_score", 0.5)),
            has_true_living_room=d.get("has_true_living_room"),
            has_ensuite=d.get("has_ensuite"),
            total_bathrooms_detected=d.get("total_bathrooms_detected"),
            has_dishwasher=d.get("has_dishwasher"),
            has_washing_machine=d.get("has_washing_machine"),
            dryer_type=str(d.get("dryer_type", "unknown")),
            kitchen_quality_score=float(d.get("kitchen_quality_score", 0.5)),
            finish_condition_score=float(d.get("finish_condition_score", 0.5)),
            bedroom_fairness_score=float(d.get("bedroom_fairness_score", 0.5)),
            has_box_room=bool(d.get("has_box_room", False)),
            has_garden_or_outdoor=bool(d.get("has_garden_or_outdoor", False)),
            has_damp_or_poor_condition=bool(d.get("has_damp_or_poor_condition", False)),
            is_whole_property=d.get("is_whole_property"),
            sharer_hmo_status=str(d.get("sharer_hmo_status", "unknown")),
            honest_take=str(d.get("honest_take", "")),
            ask_agent_questions=list(d.get("ask_agent_questions") or [])[:4],
            red_flags=list(d.get("red_flags") or [])[:5],
            evidence_notes=list(d.get("evidence_notes") or [])[:6],
            selected_photo_urls=selected_urls,
            selected_photo_labels=selected_labels,
            model_used=model_used or self.settings.gemini_model,
        )
