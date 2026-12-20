from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional


@dataclass
class Listing:
    url: str
    portal: str  # rightmove | zoopla | openrent | onthemarket | manual
    external_id: str
    title: str
    address: str
    postcode: Optional[str] = None
    monthly_rent: Optional[int] = None  # Listed rent PCM (£)
    bills_included: bool = False
    bedrooms: Optional[int] = None
    bathrooms: Optional[int] = None
    furnished_status: str = "unknown"  # furnished | part-furnished | unfurnished | flexible | unknown
    available_from: Optional[date] = None
    available_raw: str = ""
    description: str = ""
    key_features: List[str] = field(default_factory=list)
    photo_urls: List[str] = field(default_factory=list)
    floorplan_urls: List[str] = field(default_factory=list)
    agent_name: Optional[str] = None
    agent_phone: Optional[str] = None
    agent_email: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    scraped_at: datetime = field(default_factory=datetime.utcnow)


@dataclass
class CommuteInfo:
    destination: str
    minutes: Optional[int]
    route_summary: str = ""


@dataclass
class EnrichmentData:
    lat: Optional[float] = None
    lon: Optional[float] = None
    postcode: Optional[str] = None
    borough: Optional[str] = None
    est_council_tax_monthly: int = 210
    est_utilities_monthly: int = 350
    nearest_hub_name: Optional[str] = None
    nearest_hub_badge: Optional[str] = None
    nearest_hub_lines: List[str] = field(default_factory=list)
    nearest_hub_quality: float = 0.85
    walk_to_hub_minutes: Optional[float] = None
    second_hub_name: Optional[str] = None
    second_hub_lines: List[str] = field(default_factory=list)
    second_hub_quality: float = 0.85
    walk_to_second_hub_minutes: Optional[float] = None
    commutes: Dict[str, CommuteInfo] = field(default_factory=dict)
    nearest_gym_name: Optional[str] = None
    nearest_gym_walk_minutes: Optional[float] = None
    on_loud_main_road: bool = False
    near_railway_noise: bool = False
    noise_details: str = ""
    quiet_pocket_match: Optional[str] = None


@dataclass
class VisionAssessment:
    # Sub-scores on normalized 0.0 - 1.0 scales (or explicit integer scales mapped in scoring.py)
    natural_light_score: float = 0.5          # 0-1 (overall brightness + ensuite daylight)
    ensuite_natural_light_confirmed: Optional[bool] = None
    living_room_score: float = 0.5            # 0-1 (true separate lounge fitting 4-5 + dining)
    has_true_living_room: Optional[bool] = None
    has_ensuite: Optional[bool] = None
    total_bathrooms_detected: Optional[int] = None
    has_dishwasher: Optional[bool] = None
    has_washing_machine: Optional[bool] = None
    dryer_type: str = "unknown"               # separate | washer_dryer | none | unknown
    kitchen_quality_score: float = 0.5        # 0-1 (counter/fridge space + modernity)
    finish_condition_score: float = 0.5       # 0-1 (ensuite/bath quality + overall upkeep)
    bedroom_fairness_score: float = 0.5       # 0-1 (room sizes from floorplan, no box room)
    has_box_room: bool = False
    has_garden_or_outdoor: bool = False
    has_damp_or_poor_condition: bool = False
    is_whole_property: Optional[bool] = None  # False if room-only / house share / partial let
    sharer_hmo_status: str = "unknown"        # allowed | no_sharers | unknown
    honest_take: str = ""
    ask_agent_questions: List[str] = field(default_factory=list)
    red_flags: List[str] = field(default_factory=list)
    evidence_notes: List[str] = field(default_factory=list)
    selected_photo_urls: List[str] = field(default_factory=list)
    selected_photo_labels: List[str] = field(default_factory=list)
    model_used: str = ""


@dataclass
class ScoreBreakdown:
    total_score: int
    light_and_living_pts: float               # /18
    station_and_commute_pts: float            # /16
    specs_and_appliances_pts: float           # /18
    kitchen_condition_layout_pts: float       # /16
    price_value_pts: float                    # /15
    move_in_pts: float                        # /9
    street_quietness_pts: float               # /8
    penalties: float                          # negative number <= 0
    hard_rejected: bool = False
    hard_reject_reasons: List[str] = field(default_factory=list)
    penalty_reasons: List[str] = field(default_factory=list)
    biggest_losses: List[str] = field(default_factory=list)
    suggested_room_split: Dict[str, int] = field(default_factory=dict)
    effective_monthly_cost: Optional[int] = None
    tier_action: str = "skip"                 # instant_alert | digest | skip | manual_check
    summary_flags: List[str] = field(default_factory=list)


@dataclass
class ProcessedListing:
    fingerprint: str
    listing: Listing
    enrichment: EnrichmentData
    vision: VisionAssessment
    score: ScoreBreakdown
    price_drop_from: Optional[int] = None
    is_relisted: bool = False
    status: str = "new"  # new | voting | approved | contacted | skipped | rejected
