"""Live Open-Meteo weather client and CivicShield hygiene/blacklist bridge for Ember."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal

from app.models.schemas import HeatRiskResponse

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

CivicVerdict = Literal["SAFE", "CAUTION", "HIGH_RISK", "BLOCKED_BLACKLIST", "UNVERIFIED"]
UnifiedOrderVerdict = Literal[
    "SAFE_AND_HOT",
    "CAUTION",
    "COLD_RISK_HIGH",
    "AVOID_HYGIENE_RISK",
    "BLOCKED_BLACKLIST",
]


@dataclass(frozen=True)
class LiveWeatherSnapshot:
    ambient_temperature_c: float
    wind_kmh: float
    rain_mm_hr: float
    source: str


@dataclass(frozen=True)
class CivicShieldCheck:
    verdict: CivicVerdict
    personal_blacklisted: bool
    blacklist_reasons: list[str]
    hygiene_score: float | None
    fssai_format_valid: bool | None
    public_red_flag: bool
    source: str


def fetch_live_weather_open_meteo(
    lat: float,
    lon: float,
    *,
    fallback_ambient_c: float = 29.0,
    timeout: float = 6.0,
) -> LiveWeatherSnapshot:
    """Fetch live temperature, wind speed, and precipitation via Open-Meteo (free, no key)."""
    params = urllib.parse.urlencode(
        {
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "current": "temperature_2m,precipitation,wind_speed_10m",
        }
    )
    req = urllib.request.Request(  # noqa: S310
        f"{OPEN_METEO_URL}?{params}",
        headers={"User-Agent": "Ember-HeatEngine/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            payload = json.loads(resp.read(100_000).decode("utf-8"))
        current = payload.get("current") or {}
        temp = float(current["temperature_2m"])
        wind = float(current.get("wind_speed_10m", 0.0))
        rain = float(current.get("precipitation", 0.0))
        return LiveWeatherSnapshot(
            ambient_temperature_c=round(temp, 1),
            wind_kmh=round(max(0.0, wind), 1),
            rain_mm_hr=round(max(0.0, rain), 2),
            source="open_meteo_live",
        )
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, OSError):
        return LiveWeatherSnapshot(
            ambient_temperature_c=fallback_ambient_c,
            wind_kmh=0.0,
            rain_mm_hr=0.0,
            source="fallback_default",
        )


def _validate_bridge_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("civicshield_url must be a valid http(s) URL")
    return base_url.rstrip("/")


def fetch_civicshield_hygiene(
    *,
    civicshield_url: str | None,
    restaurant_id: str,
    restaurant_name: str | None = None,
    city: str | None = None,
    fssai_license: str | None = None,
    timeout: float = 5.0,
) -> CivicShieldCheck:
    """Query CivicShield `/api/v1/hygiene-check` for blacklist, FSSAI, and hygiene status."""
    if not civicshield_url:
        return CivicShieldCheck(
            verdict="UNVERIFIED",
            personal_blacklisted=False,
            blacklist_reasons=[],
            hygiene_score=None,
            fssai_format_valid=None,
            public_red_flag=False,
            source="unconfigured",
        )

    base = _validate_bridge_url(civicshield_url)
    body: dict[str, Any] = {"restaurant_id": restaurant_id}
    if restaurant_name:
        body["restaurant_name"] = restaurant_name
    if city:
        body["city"] = city
    if fssai_license:
        body["fssai_license"] = fssai_license

    req = urllib.request.Request(  # noqa: S310
        f"{base}/api/v1/hygiene-check",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Ember-CivicShieldBridge/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            data = json.loads(resp.read(200_000).decode("utf-8"))
        raw_verdict = str(data.get("verdict", "UNVERIFIED"))
        verdict: CivicVerdict = (
            raw_verdict  # type: ignore[assignment]
            if raw_verdict in {"SAFE", "CAUTION", "HIGH_RISK", "BLOCKED_BLACKLIST", "UNVERIFIED"}
            else "UNVERIFIED"
        )
        raw_score = data.get("hygiene_score")
        score = float(raw_score) if isinstance(raw_score, int | float) else None
        raw_fssai = data.get("fssai_format_valid")
        fssai_ok = raw_fssai if isinstance(raw_fssai, bool) else None
        reasons = [str(r) for r in (data.get("blacklist_reasons") or [])]
        return CivicShieldCheck(
            verdict=verdict,
            personal_blacklisted=bool(data.get("personal_blacklisted", False)),
            blacklist_reasons=reasons,
            hygiene_score=score,
            fssai_format_valid=fssai_ok,
            public_red_flag=bool(data.get("public_red_flag", False)),
            source="civicshield_live",
        )
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return CivicShieldCheck(
            verdict="UNVERIFIED",
            personal_blacklisted=False,
            blacklist_reasons=[],
            hygiene_score=None,
            fssai_format_valid=None,
            public_red_flag=False,
            source="civicshield_unreachable",
        )


def combine_order_safety_verdict(
    heat: HeatRiskResponse,
    civic: CivicShieldCheck,
) -> tuple[UnifiedOrderVerdict, str]:
    """Merge Ember thermal risk and CivicShield hygiene/blacklist status into one clear verdict."""
    if civic.personal_blacklisted or civic.verdict == "BLOCKED_BLACKLIST":
        reasons = ", ".join(civic.blacklist_reasons) or "personal avoid list"
        return (
            "BLOCKED_BLACKLIST",
            f"Blocked: this venue is on your CivicShield personal blacklist ({reasons}).",
        )
    if civic.public_red_flag or civic.verdict == "HIGH_RISK":
        return (
            "AVOID_HYGIENE_RISK",
            "Avoid: CivicShield reports verified high hygiene risk at this venue.",
        )
    if heat.risk_level == "high":
        return (
            "COLD_RISK_HIGH",
            f"High cold-food risk ({heat.predicted_arrival_temp_c} C predicted): "
            "request priority pickup or closer outlet.",
        )
    if heat.risk_level == "medium" or civic.verdict == "CAUTION":
        return (
            "CAUTION",
            "Moderate thermal or hygiene caution — review FSSAI status and packaging.",
        )
    return (
        "SAFE_AND_HOT",
        f"Good to order: predicted arrival {heat.predicted_arrival_temp_c} C "
        f"with CivicShield status {civic.verdict}.",
    )
