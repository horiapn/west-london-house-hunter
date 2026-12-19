from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from .models import Listing

logger = logging.getLogger(__name__)

POSTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b", re.IGNORECASE)
PHONE_RE = re.compile(r"\b(0\d{2,4}[\s-]?\d{3,4}[\s-]?\d{3,4})\b")
EMAIL_RE = re.compile(r"\b([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\b")

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def detect_portal(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if "rightmove" in host:
        return "rightmove"
    if "openrent" in host:
        return "openrent"
    if "zoopla" in host:
        return "zoopla"
    if "onthemarket" in host:
        return "onthemarket"
    return "manual"


def parse_uk_date(raw: str) -> Optional[date]:
    if not raw:
        return None
    s = raw.strip().lower()
    if "now" in s or "immediate" in s:
        return None  # Handled dynamically by scoring.py via available_raw

    # ISO YYYY-MM-DD
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass

    # DD/MM/YYYY
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            pass

    # e.g. "22nd February 2027" or "22 Feb 2027" or "18 Feb".
    # Use finditer (not search) so "4 bedroom house, available 20th Feb" skips "4 bedroom".
    today = date.today()
    for m in re.finditer(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]+)(?:\s+(\d{4}))?", s):
        word = m.group(2)
        if word not in MONTH_MAP or (word == "may" and not m.group(3)):
            continue
        day = int(m.group(1))
        month = MONTH_MAP[word]
        if m.group(3):
            year = int(m.group(3))
        else:
            # Infer nearest upcoming year cleanly instead of hardcoding 2026/2027
            year = today.year + (1 if month < today.month - 2 else 0)
        try:
            return date(year, month, day)
        except ValueError:
            continue

    return None


def parse_rent_pcm(text: str) -> Optional[int]:
    if not text:
        return None
    s = text.lower().replace(",", "")
    # Prefer explicit pcm
    m = re.search(r"£\s*(\d{3,5})\s*(?:pcm|per\s*month|/mo|pm)", s)
    if m:
        return int(m.group(1))
    # Weekly -> convert to PCM
    m = re.search(r"£\s*(\d{3,4})\s*(?:pw|per\s*week|/wk)", s)
    if m:
        return int(round(int(m.group(1)) * 52 / 12))
    m = re.search(r"£\s*(\d{3,5})", s)
    if m:
        val = int(m.group(1))
        return int(round(val * 52 / 12)) if val < 1800 else val
    return None


def normalize_furnished(raw: str) -> str:
    s = (raw or "").lower()
    if "unfurnished" in s and "furnished" in s.replace("unfurnished", ""):
        return "flexible"
    if "unfurnished" in s:
        return "unfurnished"
    if "part" in s:
        return "part-furnished"
    if "furnished" in s:
        return "furnished"
    if "flexible" in s or "choice" in s:
        return "flexible"
    return "unknown"


def _extract_json_object(text: str, marker: str) -> Optional[Dict[str, Any]]:
    idx = text.find(marker)
    if idx == -1:
        return None
    start = text.find("{", idx)
    if start == -1:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except json.JSONDecodeError:
                        return None
    return None


def _unflatten_devalue(flat: List[Any], idx: Any, depth: int = 0) -> Any:
    """Decode Rightmove's flattened devalue array (window.__PAGE_MODEL.data)."""
    if depth > 25 or not isinstance(idx, int):
        return idx
    if idx < 0 or idx >= len(flat):
        return None
    val = flat[idx]
    if isinstance(val, dict):
        return {k: _unflatten_devalue(flat, v, depth + 1) for k, v in val.items()}
    if isinstance(val, list):
        return [_unflatten_devalue(flat, v, depth + 1) for v in val]
    return val


def _extract_rightmove_model(html: str) -> Optional[Dict[str, Any]]:
    # 2026+ format: window.__PAGE_MODEL = {"data": "[...]"}
    raw_new = _extract_json_object(html, "window.__PAGE_MODEL =") or _extract_json_object(
        html, "window.__PAGE_MODEL="
    )
    if raw_new:
        if "propertyData" in raw_new:
            return raw_new
        if isinstance(raw_new.get("data"), str):
            try:
                flat = json.loads(raw_new["data"])
                if isinstance(flat, list) and flat:
                    decoded = _unflatten_devalue(flat, 0)
                    if isinstance(decoded, dict) and "propertyData" in decoded:
                        return decoded
            except Exception as exc:
                logger.debug("Rightmove __PAGE_MODEL devalue decode failed: %s", exc)

    # Legacy format: window.PAGE_MODEL = {...}
    raw_old = _extract_json_object(html, "window.PAGE_MODEL =") or _extract_json_object(
        html, "window.PAGE_MODEL="
    )
    if raw_old and "propertyData" in raw_old:
        return raw_old
    return None


class PortalBlockedError(Exception):
    """Raised when a portal responds with a human-verification / anti-bot gate (never bypassed)."""

    def __init__(self, portal: str, status_code: int, url: str) -> None:
        self.portal = portal
        self.status_code = status_code
        self.url = url
        super().__init__(f"{portal} returned HTTP {status_code} (anti-bot / human verification gate)")


def is_bot_challenge(status_code: int, html: str) -> bool:
    if status_code in (403, 405, 429):
        return True
    head = (html or "")[:3000].lower()
    return any(
        marker in head
        for marker in (
            "<title>human verification</title>",
            "just a moment...",
            "cf-challenge",
            "verify you are human",
            "captcha",
        )
    )


class ListingScraper:
    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-GB,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    async def fetch_listing(self, url: str) -> Listing:
        async with httpx.AsyncClient(headers=self.HEADERS, timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url)
            final_url = str(resp.url)
            portal = detect_portal(final_url)
            html = resp.text

        if is_bot_challenge(resp.status_code, html):
            raise PortalBlockedError(portal, resp.status_code, final_url)

        return self.parse_html(final_url, html)

    def parse_html(self, url: str, html: str) -> Listing:
        """Parse listing HTML whether fetched directly or captured from the user's own browser."""
        final_url = url
        portal = detect_portal(final_url)
        if portal == "rightmove":
            parsed = self._parse_rightmove(final_url, html)
            if parsed:
                return parsed
        elif portal == "openrent":
            parsed = self._parse_openrent(final_url, html)
            if parsed:
                return parsed
        elif portal == "zoopla":
            parsed = self._parse_zoopla(final_url, html)
            if parsed:
                return parsed

        return self._parse_generic(final_url, portal, html)

    def _parse_rightmove(self, url: str, html: str) -> Optional[Listing]:
        model = _extract_rightmove_model(html)
        if not model or "propertyData" not in model:
            return None
        pd = model["propertyData"]
        addr_obj = pd.get("address") or {}
        address = addr_obj.get("displayAddress") or ""
        outcode = addr_obj.get("outcode") or ""
        incode = addr_obj.get("incode") or ""
        postcode = f"{outcode} {incode}".strip() or None

        prices = pd.get("prices") or {}
        rent = parse_rent_pcm(prices.get("primaryPrice") or "") or parse_rent_pcm(
            prices.get("secondaryPrice") or ""
        )

        lettings = pd.get("lettings") or {}
        avail_raw = str(lettings.get("letAvailableDate") or "")
        furn_raw = str(lettings.get("furnishType") or "")

        loc = pd.get("location") or {}
        photos = [img["url"] for img in (pd.get("images") or []) if img.get("url")]
        floorplans = [fp["url"] for fp in (pd.get("floorplans") or []) if fp.get("url")]

        customer = pd.get("customer") or {}
        contact = pd.get("contactInfo") or {}
        phone = (contact.get("telephoneNumbers") or {}).get("localNumber")
        desc = BeautifulSoup(pd.get("text", {}).get("description") or "", "html.parser").get_text("\n", strip=True)
        features = list(pd.get("keyFeatures") or [])
        ext_id = str(pd.get("id") or "")

        return Listing(
            url=url,
            portal="rightmove",
            external_id=ext_id,
            title=pd.get("text", {}).get("pageTitle") or f"{pd.get('bedrooms', '')} bed property in {address}",
            address=address,
            postcode=postcode,
            monthly_rent=rent,
            bills_included="bills included" in desc.lower(),
            bedrooms=pd.get("bedrooms"),
            bathrooms=pd.get("bathrooms"),
            furnished_status=normalize_furnished(furn_raw or desc),
            available_from=parse_uk_date(avail_raw),
            available_raw=avail_raw,
            description=desc,
            key_features=features,
            photo_urls=photos,
            floorplan_urls=floorplans,
            agent_name=customer.get("branchDisplayName"),
            agent_phone=phone,
            agent_email=self._extract_email(desc),
            lat=loc.get("latitude"),
            lon=loc.get("longitude"),
        )

    def _parse_openrent(self, url: str, html: str) -> Optional[Listing]:
        soup = BeautifulSoup(html, "html.parser")
        title = (soup.find("h1").get_text(" ", strip=True) if soup.find("h1") else "") or (
            soup.title.get_text(strip=True) if soup.title else "OpenRent Listing"
        )
        full_text = soup.get_text("\n", strip=True)

        rent = parse_rent_pcm(full_text)
        m_beds = re.search(r"(\d)\s*Bedrooms?", full_text, re.IGNORECASE)
        beds = int(m_beds.group(1)) if m_beds else None
        m_baths = re.search(r"(\d)\s*Bathrooms?", full_text, re.IGNORECASE)
        baths = int(m_baths.group(1)) if m_baths else None

        m_avail = re.search(r"Available From[:\s]+([^\n]+)", full_text, re.IGNORECASE)
        avail_raw = m_avail.group(1).strip() if m_avail else ""

        m_furn = re.search(r"Furnishing[:\s]+([^\n]+)", full_text, re.IGNORECASE)
        furn_raw = m_furn.group(1).strip() if m_furn else ""

        photos: List[str] = []
        floorplans: List[str] = []
        for img in soup.find_all("img"):
            src = img.get("data-src") or img.get("src") or ""
            if not src:
                continue
            if src.startswith("//"):
                src = "https:" + src
            low = src.lower()
            if "imagescdn.openrent.co.uk" in low or "openrent" in low:
                if "floorplan" in low:
                    floorplans.append(src)
                elif any(ext in low for ext in (".jpg", ".jpeg", ".png", ".webp")):
                    photos.append(src)

        m_lat = re.search(r"latitude['\"]?\s*[:=]\s*([-0-9.]+)", html)
        m_lon = re.search(r"longitude['\"]?\s*[:=]\s*([-0-9.]+)", html)
        lat = float(m_lat.group(1)) if m_lat else None
        lon = float(m_lon.group(1)) if m_lon else None

        m_pc = POSTCODE_RE.search(title + " " + full_text[:2000])
        ext_id = re.search(r"/(\d{5,9})", url)

        desc_el = soup.find(id="description") or soup.find("div", class_=re.compile("description", re.I))
        desc = desc_el.get_text("\n", strip=True) if desc_el else full_text[:4000]

        return Listing(
            url=url,
            portal="openrent",
            external_id=ext_id.group(1) if ext_id else "",
            title=title,
            address=title,
            postcode=m_pc.group(1).upper() if m_pc else None,
            monthly_rent=rent,
            bills_included="bills included" in full_text.lower() and "bills not included" not in full_text.lower(),
            bedrooms=beds,
            bathrooms=baths,
            furnished_status=normalize_furnished(furn_raw or full_text[:1500]),
            available_from=parse_uk_date(avail_raw),
            available_raw=avail_raw,
            description=desc,
            photo_urls=list(dict.fromkeys(photos)),
            floorplan_urls=list(dict.fromkeys(floorplans)),
            agent_name="OpenRent Landlord",
            agent_phone=self._extract_phone(desc),
            agent_email=self._extract_email(desc),
            lat=lat,
            lon=lon,
        )

    def _parse_zoopla(self, url: str, html: str) -> Optional[Listing]:
        soup = BeautifulSoup(html, "html.parser")
        next_script = soup.find("script", id="__NEXT_DATA__")
        if next_script and next_script.string:
            try:
                nd = json.loads(next_script.string)
                listing_data = (
                    nd.get("props", {}).get("pageProps", {}).get("listingDetails")
                    or nd.get("props", {}).get("pageProps", {}).get("initialProps", {}).get("listingDetails")
                )
                if listing_data:
                    addr = listing_data.get("displayAddress") or ""
                    loc = listing_data.get("location") or {}
                    coords = loc.get("coordinates") or {}
                    rent = parse_rent_pcm(
                        (listing_data.get("pricing") or {}).get("label") or ""
                    )
                    imgs = [
                        i.get("original") or i.get("url")
                        for i in (listing_data.get("propertyImage") or [])
                        if isinstance(i, dict) and (i.get("original") or i.get("url"))
                    ]
                    fps = [
                        f.get("original") or f.get("url")
                        for f in ((listing_data.get("floorPlan") or {}).get("image") or [])
                        if isinstance(f, dict) and (f.get("original") or f.get("url"))
                    ]
                    counts = listing_data.get("counts") or {}
                    branch = listing_data.get("branch") or {}
                    desc = BeautifulSoup(
                        listing_data.get("detailedDescription") or "", "html.parser"
                    ).get_text("\n", strip=True)
                    avail_raw = str(listing_data.get("availableFrom") or "")
                    features = [
                        b for b in ((listing_data.get("features") or {}).get("bullets") or []) if isinstance(b, str)
                    ]
                    return Listing(
                        url=url,
                        portal="zoopla",
                        external_id=str(listing_data.get("listingId") or ""),
                        title=listing_data.get("title") or addr,
                        address=addr,
                        postcode=(loc.get("postalCode") or None),
                        monthly_rent=rent,
                        bills_included="bills included" in desc.lower(),
                        bedrooms=counts.get("numBedrooms"),
                        bathrooms=counts.get("numBathrooms"),
                        furnished_status=normalize_furnished(
                            str((listing_data.get("features") or {}).get("flags", {}).get("furnishedState") or desc)
                        ),
                        available_from=parse_uk_date(avail_raw),
                        available_raw=avail_raw,
                        description=desc,
                        key_features=features,
                        photo_urls=imgs,
                        floorplan_urls=fps,
                        agent_name=branch.get("name"),
                        agent_phone=branch.get("phone"),
                        agent_email=self._extract_email(desc),
                        lat=coords.get("latitude"),
                        lon=coords.get("longitude"),
                    )
            except Exception as exc:
                logger.debug("Zoopla __NEXT_DATA__ parse fallback: %s", exc)
        return None

    def _best_img_url(self, img) -> Optional[str]:
        """Prefer data-src, then largest srcset candidate, then src; skip data: URIs."""
        candidates: List[str] = []
        data_src = (img.get("data-src") or img.get("data-lazy-src") or "").strip()
        if data_src and not data_src.startswith("data:"):
            candidates.append(data_src)

        srcset = (img.get("data-srcset") or img.get("srcset") or "").strip()
        if srcset:
            best_url = ""
            best_w = -1
            for entry in srcset.split(","):
                parts = entry.strip().split()
                if not parts:
                    continue
                u = parts[0]
                if u.startswith("data:"):
                    continue
                w = 0
                if len(parts) > 1 and parts[1].endswith(("w", "x")):
                    try:
                        w = int(float(parts[1][:-1]) * (1000 if parts[1].endswith("x") else 1))
                    except ValueError:
                        w = 0
                if w >= best_w:
                    best_w = w
                    best_url = u
            if best_url:
                candidates.append(best_url)

        src = (img.get("src") or "").strip()
        if src and not src.startswith("data:"):
            candidates.append(src)

        for u in candidates:
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith("http"):
                return u
        return None

    def _parse_generic(self, url: str, portal: str, html: str) -> Listing:
        soup = BeautifulSoup(html, "html.parser")
        title = (soup.find("h1").get_text(" ", strip=True) if soup.find("h1") else "") or (
            soup.title.get_text(strip=True) if soup.title else url
        )
        text = soup.get_text("\n", strip=True)
        m_beds = re.search(r"(\d)\s*(?:bed|bedroom)", title + " " + text[:1500], re.IGNORECASE)
        m_baths = re.search(r"(\d)\s*(?:bath|bathroom)", text[:2000], re.IGNORECASE)
        m_pc = POSTCODE_RE.search(title + " " + text[:2500])

        photos: List[str] = []
        floorplans: List[str] = []
        cdn_hints = ("onthemarket", "zoocdn", "rightmove", "openrent", "cloudfront", "cloudinary", "imgix")
        skip_hints = ("logo", "icon", "avatar", "sprite", "badge", ".svg", "tracking", "pixel")
        flp_re = re.compile(r"(?:floor[-_\s]?plan|(?:^|[^a-z0-9])flp(?:[^a-z0-9]|$))", re.IGNORECASE)

        for img in soup.find_all("img"):
            u = self._best_img_url(img)
            if not u:
                continue
            low = u.lower()
            alt = (img.get("alt") or "").lower()
            if any(bad in low for bad in skip_hints):
                continue
            has_img_ext = any(ext in low.split("?")[0] for ext in (".jpg", ".jpeg", ".png", ".webp"))
            is_known_cdn = any(h in low for h in cdn_hints)
            if not (has_img_ext or is_known_cdn):
                continue
            if flp_re.search(low) or flp_re.search(alt):
                floorplans.append(u)
            else:
                photos.append(u)

        photos = list(dict.fromkeys(photos))
        floorplans = list(dict.fromkeys(floorplans))

        # Avoid pulling "Similar properties" thumbnails at bottom of page when listing ID is in CDN URLs
        m_id = re.search(r"/(\d{5,12})(?:[/?#]|$)", url)
        if m_id:
            lid = m_id.group(1)
            matching_photos = [u for u in photos if lid in u]
            if len(matching_photos) >= 3:
                photos = matching_photos
            matching_fps = [u for u in floorplans if lid in u]
            if matching_fps:
                floorplans = matching_fps

        return Listing(
            url=url,
            portal=portal,
            external_id=m_id.group(1) if m_id else "",
            title=title[:180],
            address=title[:180],
            postcode=m_pc.group(1).upper() if m_pc else None,
            monthly_rent=parse_rent_pcm(text[:2500]),
            bills_included="bills included" in text[:2500].lower(),
            bedrooms=int(m_beds.group(1)) if m_beds else None,
            bathrooms=int(m_baths.group(1)) if m_baths else None,
            furnished_status=normalize_furnished(text[:2500]),
            available_from=parse_uk_date(text[:2500]),
            description=text[:4000],
            photo_urls=photos[:40],
            floorplan_urls=floorplans[:4],
            agent_phone=self._extract_phone(text[:3000]),
            agent_email=self._extract_email(text[:3000]),
        )

    def _extract_phone(self, text: str) -> Optional[str]:
        m = PHONE_RE.search(text or "")
        return m.group(1) if m else None

    def _extract_email(self, text: str) -> Optional[str]:
        m = EMAIL_RE.search(text or "")
        return m.group(1) if m else None

    async def fetch_search_listing_urls(self, search_url: str, max_listings: int = 25) -> List[str]:
        """Extract active individual listing URLs from a Rightmove/OpenRent/Zoopla/OTM search results page."""
        async with httpx.AsyncClient(headers=self.HEADERS, timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(search_url)
            final_url = str(resp.url)
            html = resp.text
        if is_bot_challenge(resp.status_code, html):
            raise PortalBlockedError(detect_portal(final_url), resp.status_code, final_url)
        return extract_search_result_urls(final_url, html, max_listings=max_listings)


def listing_from_email_alert(url: str, subject: str = "", snippet: str = "") -> Listing:
    """Build a best-effort Listing from an email alert + URL slug without fetching a blocked portal."""
    portal = detect_portal(url)
    slug = urlparse(url).path.replace("-", " ").replace("/", " ")
    combined = f"{subject}\n{snippet}\n{slug}"

    rent = parse_rent_pcm(f"{subject} {snippet}")
    m_beds = re.search(r"\b(\d)\s*(?:bed|bedroom|br)\b", combined, re.IGNORECASE)
    beds = int(m_beds.group(1)) if m_beds else None
    m_pc = POSTCODE_RE.search(combined)
    postcode = m_pc.group(1).upper() if m_pc else None

    # Fallback: extract London outcode from URL slug/text (e.g. w12, w6, sw6, w5, w14)
    if not postcode:
        m_out = re.search(r"\b(W\d{1,2}|SW\d{1,2}|NW\d{1,2})\b", combined, re.IGNORECASE)
        if m_out:
            postcode = m_out.group(1).upper()

    # Clean readable title from subject or per-listing snippet / URL slug
    title = (subject or "").strip()
    generic_subject = re.search(r"\bnew\b|match|propert(?:y|ies) for you|alert", title, re.IGNORECASE)
    if generic_subject and snippet and len(snippet) < 700:
        title = snippet.strip()
    if not title or len(title) < 6:
        slug_clean = re.sub(r"\b\d{5,}\b", "", slug).strip()
        title = slug_clean.title() or f"{portal.title()} Listing"

    return Listing(
        url=url,
        portal=portal,
        external_id=re.search(r"(\d{5,12})", url).group(1) if re.search(r"(\d{5,12})", url) else "",
        title=title[:160],
        address=title[:160],
        postcode=postcode,
        monthly_rent=rent,
        bills_included="bills included" in combined.lower() and "bills not included" not in combined.lower(),
        bedrooms=beds,
        furnished_status=normalize_furnished(combined),
        available_from=parse_uk_date(combined),
        description=snippet[:1500],
    )


def is_single_listing_url(url: str) -> bool:
    u = (url or "").lower()
    return bool(
        re.search(r"rightmove\.co\.uk/properties/\d+", u)
        or re.search(r"openrent\.co\.uk/property-to-rent/.+/\d+", u)
        or re.search(r"zoopla\.co\.uk/to-rent/details/\d+", u)
        or re.search(r"onthemarket\.com/details/\d+", u)
    )


def extract_search_result_urls(search_url: str, html: str, max_listings: int = 25) -> List[str]:
    portal = detect_portal(search_url)
    found: List[str] = []
    seen = set()

    def _add(u: str) -> None:
        clean = u.split("#")[0].split("?")[0].rstrip("/")
        if clean not in seen and len(found) < max_listings:
            seen.add(clean)
            found.append(clean)

    if portal == "rightmove":
        # Prefer structured JSON property IDs if embedded, then anchor fallback
        for m in re.finditer(r"/properties/(\d{6,12})", html):
            _add(f"https://www.rightmove.co.uk/properties/{m.group(1)}")
    elif portal == "openrent":
        for m in re.finditer(r"href=[\"'](/property-to-rent/[^\"'#?]+/\d{5,9})[\"']", html, re.IGNORECASE):
            _add(f"https://www.openrent.co.uk{m.group(1)}")
        for m in re.finditer(r"https?://(?:www\.)?openrent\.co\.uk/property-to-rent/[^\s\"'<>#?]+/\d{5,9}", html, re.IGNORECASE):
            _add(m.group(0))
    elif portal == "zoopla":
        for m in re.finditer(r"/to-rent/details/(\d{6,12})", html):
            _add(f"https://www.zoopla.co.uk/to-rent/details/{m.group(1)}")
    elif portal == "onthemarket":
        for m in re.finditer(r"/details/(\d{6,12})", html):
            _add(f"https://www.onthemarket.com/details/{m.group(1)}")
    else:
        for m in re.finditer(r"https?://(?:www\.)?(?:rightmove\.co\.uk/properties/\d+|openrent\.co\.uk/property-to-rent/[^\s\"'<>#?]+/\d+|zoopla\.co\.uk/to-rent/details/\d+|onthemarket\.com/details/\d+)", html, re.IGNORECASE):
            _add(m.group(0))

    return found
