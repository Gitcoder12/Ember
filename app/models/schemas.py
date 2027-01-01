"""API schemas. Validation here is the trust boundary: invalid input never reaches the model."""

import re
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Identifier = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_-]{1,64}$")
]
PackagingType = Literal["insulated", "foil", "standard", "paper", "open_box", "unknown"]
RiskLevel = Literal["low", "medium", "high"]
ExpectedState = Literal["hot", "warm", "lukewarm_or_cold"]
RecommendedAction = Literal["none", "nudge", "priority_pickup"]
RiskFactorName = Literal["pickup_delay", "delivery_duration", "packaging", "cold_weather"]
TemperatureRating = Literal["hot", "warm", "lukewarm", "cold"]
RefundDecision = Literal["refund_review", "no_action"]

# A courier cannot average faster than this; larger values mean the input is inconsistent.
MAX_PLAUSIBLE_SPEED_KMH = 100.0
_HORIZONTAL_SPACES = re.compile(r" +")


def _normalize_label(value: object) -> object:
    if isinstance(value, str):
        return _HORIZONTAL_SPACES.sub("_", value.strip().lower())
    return value


def _reject_bool(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("boolean values are not valid numbers")
    return value


class HeatRiskRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "restaurant_id": "rest_123",
                    "food_category": "biryani",
                    "distance_km": 7.2,
                    "estimated_delivery_minutes": 36,
                    "pickup_delay_minutes": 8,
                    "packaging_type": "standard",
                    "ambient_temperature_c": 31.0,
                }
            ]
        },
    )

    restaurant_id: Identifier = Field(description="Restaurant identifier (letters, digits, _, -).")
    food_category: str = Field(
        pattern=r"^[a-z0-9][a-z0-9_-]{0,49}$",
        description="Meal category (e.g. biryani, soup, pizza, fries). Spaces normalize to _.",
    )
    distance_km: float = Field(
        ge=0, le=50, allow_inf_nan=False, description="Route distance in kilometres (0-50)."
    )
    estimated_delivery_minutes: int = Field(
        ge=0, le=240, description="Estimated travel time from pickup to drop-off in minutes."
    )
    pickup_delay_minutes: int = Field(
        ge=0, le=120, description="Idle wait time between packing and rider pickup in minutes."
    )
    packaging_type: PackagingType = Field(description="Thermal packaging tier.")
    ambient_temperature_c: float = Field(
        ge=-30, le=55, allow_inf_nan=False, description="Outside air temperature in Celsius."
    )

    @field_validator("food_category", "packaging_type", mode="before")
    @classmethod
    def _normalize_text(cls, value: object) -> object:
        return _normalize_label(value)

    @field_validator(
        "distance_km",
        "estimated_delivery_minutes",
        "pickup_delay_minutes",
        "ambient_temperature_c",
        mode="before",
    )
    @classmethod
    def _reject_bool_numbers(cls, value: object) -> object:
        return _reject_bool(value)

    @model_validator(mode="after")
    def _check_speed_is_physical(self) -> Self:
        if self.distance_km > 0 and self.estimated_delivery_minutes == 0:
            raise ValueError("positive distance requires positive delivery time")
        hours = max(self.estimated_delivery_minutes, 1) / 60
        if self.distance_km / hours > MAX_PLAUSIBLE_SPEED_KMH:
            raise ValueError("distance_km and estimated_delivery_minutes imply an impossible speed")
        return self


class RiskFactor(BaseModel):
    name: RiskFactorName
    contribution: float = Field(ge=0, le=1, description="Risk removed if this factor were fixed.")


class HeatRiskResponse(BaseModel):
    heat_risk: float = Field(ge=0, le=1)
    risk_level: RiskLevel
    expected_state: ExpectedState
    recommended_action: RecommendedAction
    predicted_arrival_temp_c: float
    primary_risk_factor: RiskFactorName | None
    risk_factors: list[RiskFactor]


class RatingRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "order_id": "ord_123",
                    "temperature_rating": "cold",
                    "packaging_rating": 2,
                    "predicted_heat_risk": 0.82,
                }
            ]
        },
    )

    order_id: Identifier = Field(description="Order identifier (letters, digits, _, -).")
    temperature_rating: TemperatureRating = Field(
        description="Customer-reported arrival temperature (hot, warm, lukewarm, cold)."
    )
    packaging_rating: int = Field(ge=1, le=5, description="Packaging quality rating (1-5).")
    predicted_heat_risk: float | None = Field(
        default=None,
        ge=0,
        le=1,
        allow_inf_nan=False,
        description="Optional prior heat-risk probability (0-1) for corroboration.",
    )

    @field_validator("temperature_rating", mode="before")
    @classmethod
    def _normalize_rating(cls, value: object) -> object:
        return _normalize_label(value)

    @field_validator("packaging_rating", "predicted_heat_risk", mode="before")
    @classmethod
    def _reject_bool_numbers(cls, value: object) -> object:
        return _reject_bool(value)


class RatingResponse(BaseModel):
    order_id: str
    temperature_rating: TemperatureRating
    refund_decision: RefundDecision
    model_corroborated: bool | None


class BatchOrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: Identifier
    food_category: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,49}$")
    packaging_type: PackagingType
    drop_lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    drop_lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    already_elapsed_minutes: float = Field(default=0.0, ge=0, le=120, allow_inf_nan=False)

    @field_validator("food_category", "packaging_type", mode="before")
    @classmethod
    def _norm(cls, value: object) -> object:
        return _normalize_label(value)


class BatchOptimizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rider_lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    rider_lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    orders: list[BatchOrderIn] = Field(min_length=1, max_length=10)
    ambient_temperature_c: float = Field(default=28.0, ge=-30, le=55, allow_inf_nan=False)
    wind_kmh: float = Field(default=0.0, ge=0, le=150, allow_inf_nan=False)
    rain_mm_hr: float = Field(default=0.0, ge=0, le=100, allow_inf_nan=False)
    traffic_multiplier: float = Field(default=1.0, ge=0.6, le=3.0, allow_inf_nan=False)


class BatchStopOut(BaseModel):
    order_id: str
    sequence_index: int
    leg_distance_km: float
    cumulative_minutes: float
    cold_cliff_limit_minutes: float
    predicted_arrival_temp_c: float
    cold_margin_minutes: float
    arrives_hot: bool


class BatchOptimizeResponse(BaseModel):
    algorithm: str
    total_distance_km: float
    total_duration_minutes: float
    cold_orders_count: int
    naive_nearest_cold_orders_count: int
    ordered_stops: list[BatchStopOut]


class RiderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rider_id: Identifier
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lon: float = Field(ge=-180, le=180, allow_inf_nan=False)


class DispatchOrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: Identifier
    restaurant_lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    restaurant_lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    drop_lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    drop_lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    food_category: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,49}$")
    packaging_type: PackagingType
    kitchen_prep_remaining_minutes: float = Field(default=0.0, ge=0, le=90, allow_inf_nan=False)

    @field_validator("food_category", "packaging_type", mode="before")
    @classmethod
    def _norm(cls, value: object) -> object:
        return _normalize_label(value)


class AssignRidersRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    riders: list[RiderIn] = Field(min_length=1, max_length=25)
    orders: list[DispatchOrderIn] = Field(min_length=1, max_length=25)
    ambient_temperature_c: float = Field(default=28.0, ge=-30, le=55, allow_inf_nan=False)
    wind_kmh: float = Field(default=0.0, ge=0, le=150, allow_inf_nan=False)
    rain_mm_hr: float = Field(default=0.0, ge=0, le=100, allow_inf_nan=False)
    traffic_multiplier: float = Field(default=1.0, ge=0.6, le=3.0, allow_inf_nan=False)


class RiderAssignmentOut(BaseModel):
    rider_id: str
    order_id: str
    pickup_minutes: float
    transit_minutes: float
    counter_wait_minutes: float
    recommended_dispatch_delay_minutes: float
    predicted_arrival_temp_c: float
    thermal_cost_score: float


class AssignRidersResponse(BaseModel):
    algorithm: str
    assignments: list[RiderAssignmentOut]


class OrderSafetyCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    restaurant_id: Identifier
    restaurant_name: str | None = Field(default=None, max_length=160)
    city: str | None = Field(default=None, max_length=80)
    fssai_license: str | None = Field(default=None, max_length=32)
    food_category: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,49}$")
    distance_km: float = Field(ge=0, le=50, allow_inf_nan=False)
    estimated_delivery_minutes: int = Field(ge=0, le=240)
    pickup_delay_minutes: int = Field(ge=0, le=120)
    packaging_type: PackagingType
    ambient_temperature_c: float | None = Field(default=None, ge=-30, le=55, allow_inf_nan=False)
    lat: float | None = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    lon: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    use_live_weather: bool = False

    @field_validator("food_category", "packaging_type", mode="before")
    @classmethod
    def _norm(cls, value: object) -> object:
        return _normalize_label(value)


class CivicShieldSummaryOut(BaseModel):
    verdict: Literal["SAFE", "CAUTION", "HIGH_RISK", "BLOCKED_BLACKLIST", "UNVERIFIED"]
    personal_blacklisted: bool
    blacklist_reasons: list[str]
    hygiene_score: float | None
    fssai_format_valid: bool | None
    public_red_flag: bool
    source: str


class OrderSafetyCheckResponse(BaseModel):
    unified_verdict: Literal[
        "SAFE_AND_HOT",
        "CAUTION",
        "COLD_RISK_HIGH",
        "AVOID_HYGIENE_RISK",
        "BLOCKED_BLACKLIST",
    ]
    summary: str
    cold_cliff_limit_minutes: float
    ambient_temperature_c: float
    weather_source: str
    heat: HeatRiskResponse
    civicshield: CivicShieldSummaryOut
