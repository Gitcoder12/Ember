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
