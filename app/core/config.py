"""Runtime configuration, overridable through EMBER_* environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EMBER_", env_file=".env", extra="ignore")

    # Physics assumptions. Uncalibrated until real delivery data exists.
    initial_food_temp_c: float = Field(default=75.0, gt=0, le=100, allow_inf_nan=False)
    # 57 C = FDA Food Code hot-holding minimum (BfR recommends 60 C). A safety anchor, not a
    # measure of what customers perceive as hot; ratings should refine this later.
    min_serving_temp_c: float = Field(default=57.0, gt=0, le=100, allow_inf_nan=False)
    temp_uncertainty_c: float = Field(default=5.0, gt=0, le=30, allow_inf_nan=False)

    # Decision thresholds on the heat-risk probability.
    nudge_risk_threshold: float = Field(default=0.35, ge=0, le=1, allow_inf_nan=False)
    priority_risk_threshold: float = Field(default=0.65, ge=0, le=1, allow_inf_nan=False)
    refund_corroboration_threshold: float = Field(default=0.5, ge=0, le=1, allow_inf_nan=False)

    # JSON written by `python -m app.ml.calibrate`; overrides the assumed cooling constants.
    calibration_path: Path | None = None
    # Optional CivicShield backend base URL for unified hygiene & personal blacklist checks.
    civicshield_url: str | None = None

    log_level: LogLevel = "INFO"

    @field_validator("calibration_path", "civicshield_url", mode="before")
    @classmethod
    def _empty_path_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        if self.min_serving_temp_c >= self.initial_food_temp_c:
            raise ValueError("min_serving_temp_c must be below initial_food_temp_c")
        if self.nudge_risk_threshold >= self.priority_risk_threshold:
            raise ValueError("nudge_risk_threshold must be below priority_risk_threshold")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
