"""Tests for Ember thermal dispatch optimization, Open-Meteo weather, and CivicShield bridge."""

from __future__ import annotations

import json
import urllib.error
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import app
from app.models.schemas import HeatRiskResponse
from app.services import civicshield_bridge
from app.services.dispatch_optimizer import (
    BatchOrder,
    DispatchOrder,
    RiderCandidate,
    assign_riders_min_cost,
    cold_cliff_minutes,
    effective_half_life_min,
    estimate_road_travel_minutes,
    plan_just_in_time_dispatch,
    sequence_thermal_batch,
)


def test_cold_cliff_and_convective_weather_chill() -> None:
    calm_hl = effective_half_life_min(packaging_type="paper", food_category="fries")
    storm_hl = effective_half_life_min(
        packaging_type="paper", food_category="fries", wind_kmh=30.0, rain_mm_hr=15.0
    )
    assert storm_hl < calm_hl

    # Insulated bag retains much more heat than paper in the same storm
    ins_hl = effective_half_life_min(
        packaging_type="insulated", food_category="biryani", wind_kmh=30.0, rain_mm_hr=15.0
    )
    assert ins_hl > storm_hl

    cliff_fries = cold_cliff_minutes(packaging_type="paper", food_category="fries", ambient_c=24.0)
    cliff_biryani = cold_cliff_minutes(
        packaging_type="insulated", food_category="biryani", ambient_c=24.0
    )
    assert cliff_fries < cliff_biryani
    assert (
        cold_cliff_minutes(packaging_type="standard", food_category="dal", ambient_c=60.0) == 180.0
    )
    assert (
        cold_cliff_minutes(
            packaging_type="standard",
            food_category="dal",
            ambient_c=25.0,
            initial_temp_c=50.0,
            min_serving_temp_c=57.0,
        )
        == 0.0
    )


def test_road_travel_and_jit_prep_sync() -> None:
    km_dry, min_dry = estimate_road_travel_minutes(17.385, 78.486, 17.425, 78.486, rain_mm_hr=0.0)
    km_rain, min_rain = estimate_road_travel_minutes(
        17.385, 78.486, 17.425, 78.486, rain_mm_hr=12.0
    )
    assert km_dry == km_rain > 4.0
    assert min_rain > min_dry

    hold = plan_just_in_time_dispatch(
        rider_to_restaurant_minutes=4.0, kitchen_prep_remaining_minutes=11.0
    )
    assert hold.status == "hold_for_jit_sync"
    assert hold.recommended_dispatch_delay_minutes == 7.0
    assert hold.predicted_counter_wait_minutes == 0.0

    imm = plan_just_in_time_dispatch(
        rider_to_restaurant_minutes=12.0, kitchen_prep_remaining_minutes=5.0
    )
    assert imm.status == "dispatch_immediately"
    assert imm.predicted_counter_wait_minutes == 7.0


def test_thermal_batch_prefers_fast_cooling_fries_over_nearest_insulated_biryani() -> None:
    # Biryani drop is slightly closer (1.8 km) than fries drop (2.2 km),
    # but fries in paper already waited 7 min and hit cold cliff first!
    orders = [
        BatchOrder(
            order_id="ord_biryani",
            food_category="biryani",
            packaging_type="insulated",
            drop_lat=17.400,
            drop_lon=78.486,
            already_elapsed_minutes=2.0,
        ),
        BatchOrder(
            order_id="ord_fries",
            food_category="fries",
            packaging_type="paper",
            drop_lat=17.404,
            drop_lon=78.486,
            already_elapsed_minutes=7.0,
        ),
    ]
    res = sequence_thermal_batch(
        rider_lat=17.385,
        rider_lon=78.486,
        orders=orders,
        ambient_c=22.0,
    )
    assert res.algorithm == "exact_thermal_pdptw"
    assert res.ordered_stops[0].order_id == "ord_fries"
    assert res.cold_orders_count <= res.naive_nearest_cold_orders_count

    # Empty & large (>6) heuristic paths
    assert (
        sequence_thermal_batch(rider_lat=17.385, rider_lon=78.486, orders=[]).algorithm == "empty"
    )
    many = [
        BatchOrder(
            order_id=f"ord_{i}",
            food_category="dosa" if i % 2 == 0 else "biryani",
            packaging_type="paper" if i % 2 == 0 else "insulated",
            drop_lat=17.385 + 0.004 * (i + 1),
            drop_lon=78.486,
        )
        for i in range(7)
    ]
    large_res = sequence_thermal_batch(rider_lat=17.385, rider_lon=78.486, orders=many)
    assert large_res.algorithm == "etdf_heuristic"
    assert len(large_res.ordered_stops) == 7


def test_hungarian_rider_assignment_global_optimum() -> None:
    # Rider A is near Rest 1, Rider B is near Rest 2 (plus rectangular extra rider case)
    riders = [
        RiderCandidate("rider_a", 17.385, 78.486),
        RiderCandidate("rider_b", 17.450, 78.380),
        RiderCandidate("rider_c", 17.500, 78.550),
    ]
    orders = [
        DispatchOrder("ord_1", 17.387, 78.487, 17.395, 78.490, "fries", "paper", 2.0),
        DispatchOrder("ord_2", 17.448, 78.382, 17.460, 78.390, "biryani", "insulated", 5.0),
    ]
    matches = assign_riders_min_cost(riders=riders, orders=orders, ambient_c=26.0)
    by_order = {m.order_id: m.rider_id for m in matches}
    assert by_order == {"ord_1": "rider_a", "ord_2": "rider_b"}
    assert assign_riders_min_cost(riders=[], orders=orders) == []


def test_open_meteo_and_civicshield_bridge_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def read(self, _limit: int = -1) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    # Live Open-Meteo success
    monkeypatch.setattr(
        civicshield_bridge.urllib.request,
        "urlopen",
        lambda req, timeout=6.0: _FakeResp(
            {"current": {"temperature_2m": 31.4, "wind_speed_10m": 12.2, "precipitation": 1.5}}
        ),
    )
    w = civicshield_bridge.fetch_live_weather_open_meteo(17.385, 78.486)
    assert w.source == "open_meteo_live"
    assert w.ambient_temperature_c == 31.4
    assert w.rain_mm_hr == 1.5

    # Open-Meteo network failure falls back safely
    def _boom(*args: object, **kwargs: object) -> object:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(civicshield_bridge.urllib.request, "urlopen", _boom)
    w_fb = civicshield_bridge.fetch_live_weather_open_meteo(17.385, 78.486, fallback_ambient_c=27.5)
    assert w_fb.source == "fallback_default"
    assert w_fb.ambient_temperature_c == 27.5

    # CivicShield unconfigured & invalid URL rejection
    unconf = civicshield_bridge.fetch_civicshield_hygiene(civicshield_url=None, restaurant_id="r1")
    assert unconf.source == "unconfigured"
    with pytest.raises(ValueError, match="http"):
        civicshield_bridge.fetch_civicshield_hygiene(
            civicshield_url="ftp://bad.local", restaurant_id="r1"
        )

    # CivicShield unreachable falls back safely
    unreach = civicshield_bridge.fetch_civicshield_hygiene(
        civicshield_url="http://127.0.0.1:59999",
        restaurant_id="r1",
        restaurant_name="Demo",
        city="Hyderabad",
        fssai_license="13624001000101",
    )
    assert unreach.source == "civicshield_unreachable"

    # CivicShield blacklisted live response
    monkeypatch.setattr(
        civicshield_bridge.urllib.request,
        "urlopen",
        lambda req, timeout=5.0: _FakeResp(
            {
                "verdict": "BLOCKED_BLACKLIST",
                "personal_blacklisted": True,
                "blacklist_reasons": ["oily_junk"],
                "hygiene_score": 45,
                "fssai_format_valid": True,
                "public_red_flag": False,
            }
        ),
    )
    bl = civicshield_bridge.fetch_civicshield_hygiene(
        civicshield_url="http://127.0.0.1:5000", restaurant_id="r1"
    )
    assert bl.personal_blacklisted is True
    assert bl.verdict == "BLOCKED_BLACKLIST"


def test_combine_order_safety_verdicts() -> None:
    hot_ok = HeatRiskResponse(
        heat_risk=0.1,
        risk_level="low",
        expected_state="hot",
        recommended_action="none",
        predicted_arrival_temp_c=66.0,
        primary_risk_factor=None,
        risk_factors=[],
    )
    cold_bad = HeatRiskResponse(
        heat_risk=0.85,
        risk_level="high",
        expected_state="lukewarm_or_cold",
        recommended_action="priority_pickup",
        predicted_arrival_temp_c=51.0,
        primary_risk_factor="delivery_duration",
        risk_factors=[],
    )
    med_heat = HeatRiskResponse(
        heat_risk=0.45,
        risk_level="medium",
        expected_state="warm",
        recommended_action="nudge",
        predicted_arrival_temp_c=58.0,
        primary_risk_factor="packaging",
        risk_factors=[],
    )
    safe_cs = civicshield_bridge.CivicShieldCheck(
        "SAFE", False, [], 90.0, True, False, "civicshield_live"
    )
    bl_cs = civicshield_bridge.CivicShieldCheck(
        "BLOCKED_BLACKLIST", True, ["stale_food"], 40.0, True, False, "civicshield_live"
    )
    risk_cs = civicshield_bridge.CivicShieldCheck(
        "HIGH_RISK", False, [], 42.0, True, True, "civicshield_live"
    )

    assert civicshield_bridge.combine_order_safety_verdict(hot_ok, safe_cs)[0] == "SAFE_AND_HOT"
    assert civicshield_bridge.combine_order_safety_verdict(hot_ok, bl_cs)[0] == "BLOCKED_BLACKLIST"
    assert (
        civicshield_bridge.combine_order_safety_verdict(hot_ok, risk_cs)[0] == "AVOID_HYGIENE_RISK"
    )
    assert civicshield_bridge.combine_order_safety_verdict(cold_bad, safe_cs)[0] == "COLD_RISK_HIGH"
    assert civicshield_bridge.combine_order_safety_verdict(med_heat, safe_cs)[0] == "CAUTION"


def test_api_dispatch_and_order_safety_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(app)

    batch_resp = client.post(
        "/api/v1/dispatch/optimize-batch",
        json={
            "rider_lat": 17.385,
            "rider_lon": 78.486,
            "ambient_temperature_c": 24.0,
            "orders": [
                {
                    "order_id": "ord_1",
                    "food_category": "biryani",
                    "packaging_type": "insulated",
                    "drop_lat": 17.400,
                    "drop_lon": 78.486,
                },
                {
                    "order_id": "ord_2",
                    "food_category": "fries",
                    "packaging_type": "paper",
                    "drop_lat": 17.402,
                    "drop_lon": 78.486,
                    "already_elapsed_minutes": 8.0,
                },
            ],
        },
    )
    assert batch_resp.status_code == 200
    assert batch_resp.json()["ordered_stops"][0]["order_id"] == "ord_2"

    assign_resp = client.post(
        "/api/v1/dispatch/assign-riders",
        json={
            "riders": [{"rider_id": "r1", "lat": 17.385, "lon": 78.486}],
            "orders": [
                {
                    "order_id": "o1",
                    "restaurant_lat": 17.387,
                    "restaurant_lon": 78.487,
                    "drop_lat": 17.395,
                    "drop_lon": 78.490,
                    "food_category": "dosa",
                    "packaging_type": "paper",
                    "kitchen_prep_remaining_minutes": 6.0,
                }
            ],
        },
    )
    assert assign_resp.status_code == 200
    assert assign_resp.json()["algorithm"] == "hungarian_thermal_jit"
    assert assign_resp.json()["assignments"][0]["rider_id"] == "r1"

    # Order safety check with mocked live weather + CivicShield blacklist override
    monkeypatch.setattr(
        "app.api.routes.fetch_live_weather_open_meteo",
        lambda lat, lon, fallback_ambient_c=29.0: civicshield_bridge.LiveWeatherSnapshot(
            ambient_temperature_c=26.5, wind_kmh=10.0, rain_mm_hr=2.0, source="open_meteo_live"
        ),
    )
    monkeypatch.setattr(
        "app.api.routes.fetch_civicshield_hygiene",
        lambda **kwargs: civicshield_bridge.CivicShieldCheck(
            verdict="BLOCKED_BLACKLIST",
            personal_blacklisted=True,
            blacklist_reasons=["oily_junk"],
            hygiene_score=50.0,
            fssai_format_valid=True,
            public_red_flag=False,
            source="civicshield_live",
        ),
    )
    app.dependency_overrides[get_settings] = lambda: Settings(
        civicshield_url="http://127.0.0.1:5000"
    )
    try:
        check_resp = client.post(
            "/api/v1/order-safety-check",
            json={
                "restaurant_id": "sample-in-hyd-01",
                "restaurant_name": "Demo Deccan Kitchen (Sample)",
                "city": "Hyderabad",
                "food_category": "biryani",
                "distance_km": 3.5,
                "estimated_delivery_minutes": 18,
                "pickup_delay_minutes": 2,
                "packaging_type": "insulated",
                "lat": 17.385,
                "lon": 78.486,
                "use_live_weather": True,
            },
        )
        assert check_resp.status_code == 200
        body = check_resp.json()
        assert body["unified_verdict"] == "BLOCKED_BLACKLIST"
        assert body["weather_source"] == "open_meteo_live"
        assert body["civicshield"]["personal_blacklisted"] is True

        # Non-live weather fallback branch
        check_resp2 = client.post(
            "/api/v1/order-safety-check",
            json={
                "restaurant_id": "sample-in-hyd-01",
                "food_category": "biryani",
                "distance_km": 3.5,
                "estimated_delivery_minutes": 18,
                "pickup_delay_minutes": 2,
                "packaging_type": "insulated",
                "use_live_weather": False,
            },
        )
        assert check_resp2.status_code == 200
        assert check_resp2.json()["weather_source"] == "default"
    finally:
        app.dependency_overrides.clear()
