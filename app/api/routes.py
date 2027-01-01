import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from app.core.config import Settings, get_settings
from app.models.schemas import (
    AssignRidersRequest,
    AssignRidersResponse,
    BatchOptimizeRequest,
    BatchOptimizeResponse,
    BatchStopOut,
    CivicShieldSummaryOut,
    HeatRiskRequest,
    HeatRiskResponse,
    OrderSafetyCheckRequest,
    OrderSafetyCheckResponse,
    RatingRequest,
    RatingResponse,
    RiderAssignmentOut,
)
from app.services.civicshield_bridge import (
    combine_order_safety_verdict,
    fetch_civicshield_hygiene,
    fetch_live_weather_open_meteo,
)
from app.services.dispatch_optimizer import (
    BatchOrder,
    DispatchOrder,
    RiderCandidate,
    assign_riders_min_cost,
    cold_cliff_minutes,
    sequence_thermal_batch,
)
from app.services.heat_prediction import predict_heat_risk, resolve_parameters
from app.services.refund_engine import assess_refund

logger = logging.getLogger("ember.api")
router = APIRouter()

SettingsDep = Annotated[Settings, Depends(get_settings)]


@router.post(
    "/predictions/heat-risk",
    response_model=HeatRiskResponse,
    tags=["predictions"],
    summary="Predict cold-meal arrival risk",
)
def heat_risk(
    payload: HeatRiskRequest, request: Request, settings: SettingsDep
) -> HeatRiskResponse:
    """Estimate arrival temperature, cold-meal probability, action, and counterfactual causes."""
    result = predict_heat_risk(payload, settings)
    logger.info(
        "heat_risk request_id=%s risk=%.3f action=%s",
        getattr(request.state, "request_id", "-"),
        result.heat_risk,
        result.recommended_action,
    )
    return result


@router.post(
    "/ratings",
    response_model=RatingResponse,
    tags=["ratings"],
    summary="Evaluate a post-delivery heat rating",
)
def evaluate_rating(payload: RatingRequest, settings: SettingsDep) -> RatingResponse:
    """Evaluate a heat rating for refund triage. Persistence is not implemented yet."""
    assessment = assess_refund(payload.temperature_rating, payload.predicted_heat_risk, settings)
    return RatingResponse(
        order_id=payload.order_id,
        temperature_rating=payload.temperature_rating,
        refund_decision=assessment.decision,
        model_corroborated=assessment.model_corroborated,
    )


@router.post(
    "/dispatch/optimize-batch",
    response_model=BatchOptimizeResponse,
    tags=["dispatch"],
    summary="Sequence batched orders by thermal deadline (ETDF-PDPTW)",
)
def optimize_batch(payload: BatchOptimizeRequest, settings: SettingsDep) -> BatchOptimizeResponse:
    """Order multi-drop deliveries to minimize cold meals & total heat loss."""
    params = resolve_parameters(settings)
    orders = [
        BatchOrder(
            order_id=o.order_id,
            food_category=o.food_category,
            packaging_type=o.packaging_type,
            drop_lat=o.drop_lat,
            drop_lon=o.drop_lon,
            already_elapsed_minutes=o.already_elapsed_minutes,
        )
        for o in payload.orders
    ]
    res = sequence_thermal_batch(
        rider_lat=payload.rider_lat,
        rider_lon=payload.rider_lon,
        orders=orders,
        ambient_c=payload.ambient_temperature_c,
        initial_temp_c=settings.initial_food_temp_c,
        min_serving_temp_c=settings.min_serving_temp_c,
        wind_kmh=payload.wind_kmh,
        rain_mm_hr=payload.rain_mm_hr,
        traffic_multiplier=payload.traffic_multiplier,
        parameters=params,
    )
    return BatchOptimizeResponse(
        algorithm=res.algorithm,
        total_distance_km=res.total_distance_km,
        total_duration_minutes=res.total_duration_minutes,
        cold_orders_count=res.cold_orders_count,
        naive_nearest_cold_orders_count=res.naive_nearest_cold_orders_count,
        ordered_stops=[
            BatchStopOut(
                order_id=s.order_id,
                sequence_index=s.sequence_index,
                leg_distance_km=s.leg_distance_km,
                cumulative_minutes=s.cumulative_minutes,
                cold_cliff_limit_minutes=s.cold_cliff_limit_minutes,
                predicted_arrival_temp_c=s.predicted_arrival_temp_c,
                cold_margin_minutes=s.cold_margin_minutes,
                arrives_hot=s.arrives_hot,
            )
            for s in res.ordered_stops
        ],
    )


@router.post(
    "/dispatch/assign-riders",
    response_model=AssignRidersResponse,
    tags=["dispatch"],
    summary="Assign riders to orders via Hungarian min-cost thermal matching + JIT sync",
)
def assign_riders(payload: AssignRidersRequest, settings: SettingsDep) -> AssignRidersResponse:
    """Globally match riders to orders to minimize counter wait and transit cooling."""
    params = resolve_parameters(settings)
    riders = [RiderCandidate(rider_id=r.rider_id, lat=r.lat, lon=r.lon) for r in payload.riders]
    orders = [
        DispatchOrder(
            order_id=o.order_id,
            restaurant_lat=o.restaurant_lat,
            restaurant_lon=o.restaurant_lon,
            drop_lat=o.drop_lat,
            drop_lon=o.drop_lon,
            food_category=o.food_category,
            packaging_type=o.packaging_type,
            kitchen_prep_remaining_minutes=o.kitchen_prep_remaining_minutes,
        )
        for o in payload.orders
    ]
    matches = assign_riders_min_cost(
        riders=riders,
        orders=orders,
        ambient_c=payload.ambient_temperature_c,
        initial_temp_c=settings.initial_food_temp_c,
        min_serving_temp_c=settings.min_serving_temp_c,
        wind_kmh=payload.wind_kmh,
        rain_mm_hr=payload.rain_mm_hr,
        traffic_multiplier=payload.traffic_multiplier,
        parameters=params,
    )
    return AssignRidersResponse(
        algorithm="hungarian_thermal_jit",
        assignments=[
            RiderAssignmentOut(
                rider_id=m.rider_id,
                order_id=m.order_id,
                pickup_minutes=m.pickup_minutes,
                transit_minutes=m.transit_minutes,
                counter_wait_minutes=m.counter_wait_minutes,
                recommended_dispatch_delay_minutes=m.recommended_dispatch_delay_minutes,
                predicted_arrival_temp_c=m.predicted_arrival_temp_c,
                thermal_cost_score=m.thermal_cost_score,
            )
            for m in matches
        ],
    )


@router.post(
    "/order-safety-check",
    response_model=OrderSafetyCheckResponse,
    tags=["civicshield"],
    summary="Unified Ember heat-risk + CivicShield hygiene & personal blacklist check",
)
def order_safety_check(
    payload: OrderSafetyCheckRequest, settings: SettingsDep
) -> OrderSafetyCheckResponse:
    """Combine Newton cooling prediction (optional live Open-Meteo weather) with CivicShield."""
    wind_kmh = 0.0
    rain_mm_hr = 0.0
    if payload.use_live_weather and payload.lat is not None and payload.lon is not None:
        weather = fetch_live_weather_open_meteo(
            payload.lat,
            payload.lon,
            fallback_ambient_c=payload.ambient_temperature_c
            if payload.ambient_temperature_c is not None
            else 29.0,
        )
        ambient_c = weather.ambient_temperature_c
        wind_kmh = weather.wind_kmh
        rain_mm_hr = weather.rain_mm_hr
        weather_source = weather.source
    else:
        ambient_c = (
            payload.ambient_temperature_c if payload.ambient_temperature_c is not None else 29.0
        )
        weather_source = (
            "caller_supplied" if payload.ambient_temperature_c is not None else "default"
        )

    heat_req = HeatRiskRequest(
        restaurant_id=payload.restaurant_id,
        food_category=payload.food_category,
        distance_km=payload.distance_km,
        estimated_delivery_minutes=payload.estimated_delivery_minutes,
        pickup_delay_minutes=payload.pickup_delay_minutes,
        packaging_type=payload.packaging_type,
        ambient_temperature_c=ambient_c,
    )
    heat = predict_heat_risk(heat_req, settings)
    params = resolve_parameters(settings)
    cliff = cold_cliff_minutes(
        packaging_type=payload.packaging_type,
        food_category=payload.food_category,
        ambient_c=ambient_c,
        initial_temp_c=settings.initial_food_temp_c,
        min_serving_temp_c=settings.min_serving_temp_c,
        wind_kmh=wind_kmh,
        rain_mm_hr=rain_mm_hr,
        parameters=params,
    )
    civic = fetch_civicshield_hygiene(
        civicshield_url=settings.civicshield_url,
        restaurant_id=payload.restaurant_id,
        restaurant_name=payload.restaurant_name,
        city=payload.city,
        fssai_license=payload.fssai_license,
    )
    verdict, summary = combine_order_safety_verdict(heat, civic)
    return OrderSafetyCheckResponse(
        unified_verdict=verdict,
        summary=summary,
        cold_cliff_limit_minutes=cliff,
        ambient_temperature_c=ambient_c,
        weather_source=weather_source,
        heat=heat,
        civicshield=CivicShieldSummaryOut(
            verdict=civic.verdict,
            personal_blacklisted=civic.personal_blacklisted,
            blacklist_reasons=civic.blacklist_reasons,
            hygiene_score=civic.hygiene_score,
            fssai_format_valid=civic.fssai_format_valid,
            public_red_flag=civic.public_red_flag,
            source=civic.source,
        ),
    )
