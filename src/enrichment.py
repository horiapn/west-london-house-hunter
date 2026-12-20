from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import date, timedelta
from typing import Dict, Optional, Tuple
import httpx

from .config import (
    BOROUGH_MONTHLY_COUNCIL_TAX,
    DEFAULT_MONTHLY_COUNCIL_TAX,
    DESTINATIONS,
    ESTIMATED_MONTHLY_UTILITIES,
    NOISY_ROAD_KEYWORDS,
    QUIET_POCKET_KEYWORDS,
    QUIET_POCKET_SECTORS,
    Settings,
    StationHub,
    TARGET_HUBS,
)
from .models import CommuteInfo, EnrichmentData, Listing

logger = logging.getLogger(__name__)

POSTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b", re.IGNORECASE)


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def estimate_walk_minutes(meters: float) -> float:
    # Urban street factor (~1.28x straight line) at 80 m/min (4.8 km/h)
    return round((meters * 1.28) / 80.0, 1)


def find_top_two_hubs(lat: float, lon: float) -> Tuple[Tuple[StationHub, float], Tuple[StationHub, float]]:
    """Return the two closest Tube/Overground stations by estimated walk time."""
    ranked = sorted(
        ((hub, estimate_walk_minutes(haversine_meters(lat, lon, hub.lat, hub.lon))) for hub in TARGET_HUBS),
        key=lambda item: item[1],
    )
    return ranked[0], ranked[1]


def find_best_hub(lat: float, lon: float) -> Tuple[StationHub, float]:
    first, _ = find_top_two_hubs(lat, lon)
    return first


def _next_representative_monday() -> str:
    """Return a clean upcoming non-holiday weekday YYYYMMDD for TfL timetable queries."""
    d = date.today() + timedelta(days=7)
    # Advance to Monday (weekday == 0); skip late-Dec holiday week
    while d.weekday() != 0 or (d.month == 12 and d.day >= 22) or (d.month == 1 and d.day <= 3):
        d += timedelta(days=1)
    return d.strftime("%Y%m%d")


def _street_address_only(address: str) -> str:
    """Normalise address and strip 'near X station' phrases to avoid false road-noise hits."""
    s = (address or "").lower()
    s = re.sub(r"\b(?:near|moments from|close to|opposite|off)\s+[^,]+", "", s)
    s = re.sub(r"\b[a-z\s]+station\b", "", s)
    return s.strip()


class Enricher:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._tfl_cache: Dict[str, CommuteInfo] = {}
        self._tfl_sem = asyncio.Semaphore(3)

    async def enrich(self, listing: Listing) -> EnrichmentData:
        data = EnrichmentData()
        beds = listing.bedrooms if listing.bedrooms in (4, 5) else 4
        data.est_utilities_monthly = ESTIMATED_MONTHLY_UTILITIES.get(beds, 350)

        # Extract postcode from listing or address text
        postcode = listing.postcode
        if not postcode:
            m = POSTCODE_RE.search(f"{listing.address} {listing.title} {listing.description}")
            if m:
                postcode = m.group(1).upper()
        data.postcode = postcode
        data.lat = listing.lat
        data.lon = listing.lon

        async with httpx.AsyncClient(timeout=15.0, headers={"User-Agent": "WestLondonHouseHunter/1.0"}) as client:
            # 1. Geocode & borough via postcodes.io
            await self._geocode_postcodes_io(client, data)

            # 2. Street-address + postcode-sector checks for quiet pockets & noisy roads
            addr_only = _street_address_only(listing.address)
            for pocket in QUIET_POCKET_KEYWORDS:
                if pocket in addr_only:
                    data.quiet_pocket_match = pocket.title()
                    break
            if not data.quiet_pocket_match and data.postcode:
                # Match postcode sector e.g. "W14 0AU" -> "W14 0"
                pc_norm = re.sub(r"\s+", " ", data.postcode.strip().upper())
                m_sec = re.match(r"^([A-Z]{1,2}\d[A-Z\d]?\s+\d)", pc_norm)
                if m_sec and m_sec.group(1) in QUIET_POCKET_SECTORS:
                    data.quiet_pocket_match = QUIET_POCKET_SECTORS[m_sec.group(1)]
            for road in NOISY_ROAD_KEYWORDS:
                if road in addr_only:
                    data.on_loud_main_road = True
                    data.noise_details = road.title()
                    break

            if data.lat is not None and data.lon is not None:
                # 3. Closest two hubs + real TfL walking times + live commutes + OSM check concurrently
                (hub1, est_walk1), (hub2, est_walk2) = find_top_two_hubs(data.lat, data.lon)

                walk1_task = self._tfl_walk_minutes(client, data.lat, data.lon, hub1.lat, hub1.lon)
                walk2_task = self._tfl_walk_minutes(client, data.lat, data.lon, hub2.lat, hub2.lon)
                tfl_tasks = [
                    self._tfl_journey(client, data.lat, data.lon, name, dlat, dlon, dep_time)
                    for name, (dlat, dlon, dep_time) in DESTINATIONS.items()
                ]
                osm_task = self._osm_noise_and_gym_check(client, data.lat, data.lon)
                results = await asyncio.gather(
                    walk1_task, walk2_task, *tfl_tasks, osm_task, return_exceptions=True
                )

                w1 = results[0] if isinstance(results[0], (int, float)) else est_walk1
                w2 = results[1] if isinstance(results[1], (int, float)) else est_walk2

                # Order the two closest stations strictly by real walking time
                pair = sorted([(hub1, float(w1)), (hub2, float(w2))], key=lambda x: x[1])
                (primary_hub, primary_walk), (sec_hub, sec_walk) = pair[0], pair[1]

                data.nearest_hub_name = primary_hub.name
                data.nearest_hub_badge = primary_hub.area_badge
                data.nearest_hub_lines = list(primary_hub.lines)
                data.nearest_hub_quality = primary_hub.hub_quality
                data.walk_to_hub_minutes = primary_walk

                data.second_hub_name = sec_hub.name
                data.second_hub_lines = list(sec_hub.lines)
                data.second_hub_quality = sec_hub.hub_quality
                data.walk_to_second_hub_minutes = sec_walk

                dest_results = results[2:-1]
                for name, res in zip(DESTINATIONS.keys(), dest_results):
                    if isinstance(res, CommuteInfo):
                        data.commutes[name] = res

                osm_res = results[-1]
                if isinstance(osm_res, dict):
                    if osm_res.get("loud_road"):
                        data.on_loud_main_road = True
                        if not data.noise_details:
                            data.noise_details = osm_res["loud_road"]
                    if osm_res.get("near_rail"):
                        data.near_railway_noise = True
                    if osm_res.get("gym_name"):
                        data.nearest_gym_name = osm_res["gym_name"]
                        data.nearest_gym_walk_minutes = osm_res["gym_walk"]

        return data

    async def _geocode_postcodes_io(self, client: httpx.AsyncClient, data: EnrichmentData) -> None:
        try:
            if data.postcode:
                pc = data.postcode.replace(" ", "")
                if len(pc) >= 5:
                    resp = await client.get(f"https://api.postcodes.io/postcodes/{pc}")
                    if resp.status_code == 200:
                        res = resp.json().get("result") or {}
                        data.lat = data.lat or res.get("latitude")
                        data.lon = data.lon or res.get("longitude")
                        data.postcode = res.get("postcode") or data.postcode
                        data.borough = res.get("admin_district")
                else:
                    # Outcode-only fallback (e.g., W12, W6, SW6 from email/URL slug)
                    resp = await client.get(f"https://api.postcodes.io/outcodes/{pc}")
                    if resp.status_code == 200:
                        res = resp.json().get("result") or {}
                        data.lat = data.lat or res.get("latitude")
                        data.lon = data.lon or res.get("longitude")
                        districts = res.get("admin_district") or []
                        if isinstance(districts, list) and districts:
                            data.borough = districts[0]
                        elif isinstance(districts, str):
                            data.borough = districts
            elif data.lat is not None and data.lon is not None:
                resp = await client.get(
                    "https://api.postcodes.io/postcodes",
                    params={"lon": data.lon, "lat": data.lat, "limit": 1},
                )
                if resp.status_code == 200:
                    results = resp.json().get("result") or []
                    if results:
                        data.postcode = results[0].get("postcode")
                        data.borough = results[0].get("admin_district")

            if data.borough:
                data.est_council_tax_monthly = BOROUGH_MONTHLY_COUNCIL_TAX.get(
                    data.borough, DEFAULT_MONTHLY_COUNCIL_TAX
                )
        except Exception as exc:
            logger.warning("postcodes.io lookup failed: %s", exc)

    async def _tfl_walk_minutes(
        self, client: httpx.AsyncClient, lat1: float, lon1: float, lat2: float, lon2: float
    ) -> Optional[float]:
        params = {"mode": "walking"}
        if self.settings.tfl_app_key:
            params["app_key"] = self.settings.tfl_app_key
        url = f"https://api.tfl.gov.uk/Journey/JourneyResults/{lat1:.5f},{lon1:.5f}/to/{lat2:.5f},{lon2:.5f}"
        try:
            async with self._tfl_sem:
                resp = await client.get(url, params=params)
            if resp.status_code == 200:
                journeys = resp.json().get("journeys") or []
                if journeys:
                    return float(min(j["duration"] for j in journeys))
        except Exception as exc:
            logger.debug("TfL walking lookup failed: %s", exc)
        return None

    async def _tfl_journey(
        self,
        client: httpx.AsyncClient,
        lat: float,
        lon: float,
        dest_name: str,
        dlat: float,
        dlon: float,
        dep_time: str,
    ) -> CommuteInfo:
        cache_key = f"{lat:.3f},{lon:.3f}->{dest_name}"
        if cache_key in self._tfl_cache:
            return self._tfl_cache[cache_key]

        params = {
            "date": _next_representative_monday(),
            "time": dep_time,
            "timeIs": "Departing",
        }
        if self.settings.tfl_app_key:
            params["app_key"] = self.settings.tfl_app_key

        url = f"https://api.tfl.gov.uk/Journey/JourneyResults/{lat:.5f},{lon:.5f}/to/{dlat:.5f},{dlon:.5f}"
        try:
            async with self._tfl_sem:
                resp = await client.get(url, params=params)
            if resp.status_code == 200:
                journeys = resp.json().get("journeys") or []
                if journeys:
                    best = min(journeys, key=lambda j: j["duration"])
                    lines = []
                    for leg in best.get("legs", []):
                        mode = leg.get("mode", {}).get("name", "")
                        if mode and mode != "walking":
                            ro = (leg.get("routeOptions") or [{}])[0].get("name", mode)
                            if not lines or lines[-1] != ro:
                                lines.append(ro)
                    info = CommuteInfo(
                        destination=dest_name,
                        minutes=int(best["duration"]),
                        route_summary=" → ".join(lines) if lines else "Walk",
                    )
                    self._tfl_cache[cache_key] = info
                    return info
        except Exception as exc:
            logger.warning("TfL journey lookup failed for %s: %s", dest_name, exc)

        return CommuteInfo(destination=dest_name, minutes=None, route_summary="N/A")

    async def _osm_noise_and_gym_check(
        self, client: httpx.AsyncClient, lat: float, lon: float
    ) -> Dict:
        """Query OpenStreetMap Overpass for immediate A-road/rail noise (<=45m) & nearby gyms (<=900m)."""
        query = f"""
        [out:json][timeout:10];
        (
          way(around:45,{lat:.5f},{lon:.5f})["highway"~"^(motorway|trunk|primary)$"];
          way(around:40,{lat:.5f},{lon:.5f})["railway"~"^(rail|subway|light_rail)$"]["tunnel"!="yes"];
          node(around:900,{lat:.5f},{lon:.5f})["leisure"="fitness_centre"];
          way(around:900,{lat:.5f},{lon:.5f})["leisure"="fitness_centre"];
        );
        out center tags;
        """
        out: Dict = {"loud_road": None, "near_rail": False, "gym_name": None, "gym_walk": None}
        try:
            resp = await client.post(
                "https://overpass-api.de/api/interpreter",
                data={"data": query},
                timeout=12.0,
            )
            if resp.status_code != 200:
                return out
            elements = resp.json().get("elements") or []
            best_gym_dist = 999999.0
            for el in elements:
                tags = el.get("tags") or {}
                if tags.get("highway") in ("motorway", "trunk", "primary"):
                    out["loud_road"] = tags.get("name") or tags.get("ref") or tags.get("highway")
                elif tags.get("railway") in ("rail", "subway", "light_rail"):
                    out["near_rail"] = True
                elif tags.get("leisure") == "fitness_centre" and tags.get("name"):
                    glat = el.get("lat") or (el.get("center") or {}).get("lat")
                    glon = el.get("lon") or (el.get("center") or {}).get("lon")
                    if glat and glon:
                        d = haversine_meters(lat, lon, glat, glon)
                        if d < best_gym_dist:
                            best_gym_dist = d
                            out["gym_name"] = tags["name"]
                            out["gym_walk"] = estimate_walk_minutes(d)
        except Exception as exc:
            logger.debug("OSM Overpass check failed (non-fatal): %s", exc)
        return out
