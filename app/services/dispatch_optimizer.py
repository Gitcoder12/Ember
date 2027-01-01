"""Thermal-aware delivery dispatch & routing algorithms for fast, hot food delivery.

Combines Newton's Law of Cooling (with convective wind/rain adjustment) with:
  1. Analytical Cold-Cliff deadline calculation (`cold_cliff_minutes`).
  2. Road-circuity & rain-adjusted travel-time estimation (`estimate_road_travel_minutes`).
  3. Just-In-Time kitchen prep synchronization (`plan_just_in_time_dispatch`).
  4. Thermal-Constrained Batch Sequencing (`sequence_thermal_batch` / ETDF-PDPTW).
  5. Exact Hungarian Algorithm min-cost rider assignment (`assign_riders_min_cost`).
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass

from app.services.cooling import DEFAULT_PARAMETERS, CoolingParameters, cooled_temperature_c

EARTH_RADIUS_KM = 6371.0
URBAN_ROAD_CIRCUITY = 1.35
BASE_URBAN_SPEED_KMH = 22.0
DROP_HANDOFF_MINUTES = 2.0


def effective_half_life_min(
    *,
    packaging_type: str,
    food_category: str,
    wind_kmh: float = 0.0,
    rain_mm_hr: float = 0.0,
    parameters: CoolingParameters = DEFAULT_PARAMETERS,
) -> float:
    """Adjust Newton cooling half-life for wind and monsoon rain convective heat loss."""
    base = parameters.half_life_min(packaging_type, food_category)
    wind_factor = 1.0 + 0.008 * max(0.0, wind_kmh)
    rain_factor = 1.0 + 0.03 * max(0.0, rain_mm_hr)
    # Insulated bags shield heavily from convective chill; open/paper boxes lose heat faster.
    shielding = 0.35 if packaging_type == "insulated" else 1.0
    penalty = 1.0 + shielding * ((wind_factor * rain_factor) - 1.0)
    return max(5.0, base / penalty)


def cold_cliff_minutes(
    *,
    packaging_type: str,
    food_category: str,
    ambient_c: float,
    initial_temp_c: float = 75.0,
    min_serving_temp_c: float = 57.0,
    wind_kmh: float = 0.0,
    rain_mm_hr: float = 0.0,
    parameters: CoolingParameters = DEFAULT_PARAMETERS,
) -> float:
    """Analytical inverse of Newton's Law: minutes until food drops to `min_serving_temp_c`."""
    if ambient_c >= min_serving_temp_c:
        return 180.0
    if initial_temp_c <= min_serving_temp_c:
        return 0.0
    ratio = (initial_temp_c - ambient_c) / (min_serving_temp_c - ambient_c)
    hl = effective_half_life_min(
        packaging_type=packaging_type,
        food_category=food_category,
        wind_kmh=wind_kmh,
        rain_mm_hr=rain_mm_hr,
        parameters=parameters,
    )
    return round(hl * math.log2(ratio), 2)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two WGS84 coordinates in kilometres."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def estimate_road_travel_minutes(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    *,
    rain_mm_hr: float = 0.0,
    traffic_multiplier: float = 1.0,
    speed_kmh: float = BASE_URBAN_SPEED_KMH,
) -> tuple[float, float]:
    """Return `(road_distance_km, travel_minutes)` with urban road circuity & rain damping."""
    straight_km = haversine_km(lat1, lon1, lat2, lon2)
    road_km = round(straight_km * URBAN_ROAD_CIRCUITY, 3)
    rain_slowdown = 1.0 + min(0.65, 0.04 * max(0.0, rain_mm_hr))
    eff_speed = max(6.0, speed_kmh / (rain_slowdown * max(0.6, traffic_multiplier)))
    minutes = round((road_km / eff_speed) * 60.0, 2)
    return road_km, minutes


@dataclass(frozen=True)
class JitDispatchPlan:
    recommended_dispatch_delay_minutes: float
    predicted_counter_wait_minutes: float
    rider_wait_at_restaurant_minutes: float
    status: str


def plan_just_in_time_dispatch(
    *,
    rider_to_restaurant_minutes: float,
    kitchen_prep_remaining_minutes: float,
) -> JitDispatchPlan:
    """Synchronize rider arrival with kitchen readiness to eliminate hot-food counter wait."""
    if rider_to_restaurant_minutes >= kitchen_prep_remaining_minutes:
        counter_wait = round(rider_to_restaurant_minutes - kitchen_prep_remaining_minutes, 2)
        return JitDispatchPlan(
            recommended_dispatch_delay_minutes=0.0,
            predicted_counter_wait_minutes=counter_wait,
            rider_wait_at_restaurant_minutes=0.0,
            status="dispatch_immediately",
        )
    delay = round(kitchen_prep_remaining_minutes - rider_to_restaurant_minutes, 2)
    return JitDispatchPlan(
        recommended_dispatch_delay_minutes=delay,
        predicted_counter_wait_minutes=0.0,
        rider_wait_at_restaurant_minutes=0.0,
        status="hold_for_jit_sync",
    )


@dataclass(frozen=True)
class BatchOrder:
    order_id: str
    food_category: str
    packaging_type: str
    drop_lat: float
    drop_lon: float
    already_elapsed_minutes: float = 0.0


@dataclass(frozen=True)
class BatchStopResult:
    order_id: str
    sequence_index: int
    leg_distance_km: float
    cumulative_minutes: float
    cold_cliff_limit_minutes: float
    predicted_arrival_temp_c: float
    cold_margin_minutes: float
    arrives_hot: bool


@dataclass(frozen=True)
class BatchSequenceResult:
    ordered_stops: list[BatchStopResult]
    total_distance_km: float
    total_duration_minutes: float
    cold_orders_count: int
    naive_nearest_cold_orders_count: int
    algorithm: str


def _evaluate_order_sequence(
    *,
    start_lat: float,
    start_lon: float,
    seq: tuple[BatchOrder, ...],
    ambient_c: float,
    initial_temp_c: float,
    min_serving_temp_c: float,
    wind_kmh: float,
    rain_mm_hr: float,
    traffic_multiplier: float,
    parameters: CoolingParameters,
) -> tuple[list[BatchStopResult], float, float, int, float]:
    cur_lat, cur_lon = start_lat, start_lon
    cum_min = 0.0
    total_km = 0.0
    cold_count = 0
    thermal_penalty = 0.0
    stops: list[BatchStopResult] = []

    for idx, order in enumerate(seq, start=1):
        leg_km, leg_min = estimate_road_travel_minutes(
            cur_lat,
            cur_lon,
            order.drop_lat,
            order.drop_lon,
            rain_mm_hr=rain_mm_hr,
            traffic_multiplier=traffic_multiplier,
        )
        cum_min += leg_min + (DROP_HANDOFF_MINUTES if idx > 1 else 0.0)
        total_km += leg_km
        exposure = order.already_elapsed_minutes + cum_min
        hl = effective_half_life_min(
            packaging_type=order.packaging_type,
            food_category=order.food_category,
            wind_kmh=wind_kmh,
            rain_mm_hr=rain_mm_hr,
            parameters=parameters,
        )
        arr_c = cooled_temperature_c(
            initial_c=initial_temp_c,
            ambient_c=ambient_c,
            minutes=exposure,
            half_life_min=hl,
        )
        cliff = cold_cliff_minutes(
            packaging_type=order.packaging_type,
            food_category=order.food_category,
            ambient_c=ambient_c,
            initial_temp_c=initial_temp_c,
            min_serving_temp_c=min_serving_temp_c,
            wind_kmh=wind_kmh,
            rain_mm_hr=rain_mm_hr,
            parameters=parameters,
        )
        margin = round(cliff - exposure, 2)
        arrives_hot = arr_c >= min_serving_temp_c
        if not arrives_hot:
            cold_count += 1
            thermal_penalty += 100.0 + (min_serving_temp_c - arr_c) * 10.0
        thermal_penalty += max(0.0, initial_temp_c - arr_c)
        stops.append(
            BatchStopResult(
                order_id=order.order_id,
                sequence_index=idx,
                leg_distance_km=round(leg_km, 3),
                cumulative_minutes=round(cum_min, 2),
                cold_cliff_limit_minutes=cliff,
                predicted_arrival_temp_c=round(arr_c, 1),
                cold_margin_minutes=margin,
                arrives_hot=arrives_hot,
            )
        )
        cur_lat, cur_lon = order.drop_lat, order.drop_lon

    return stops, round(total_km, 3), round(cum_min, 2), cold_count, thermal_penalty


def _nearest_neighbor_sequence(
    start_lat: float, start_lon: float, orders: list[BatchOrder]
) -> tuple[BatchOrder, ...]:
    remaining = list(orders)
    ordered: list[BatchOrder] = []
    cur_lat, cur_lon = start_lat, start_lon
    while remaining:
        nxt = min(remaining, key=lambda o: haversine_km(cur_lat, cur_lon, o.drop_lat, o.drop_lon))
        ordered.append(nxt)
        remaining.remove(nxt)
        cur_lat, cur_lon = nxt.drop_lat, nxt.drop_lon
    return tuple(ordered)


def sequence_thermal_batch(
    *,
    rider_lat: float,
    rider_lon: float,
    orders: list[BatchOrder],
    ambient_c: float = 28.0,
    initial_temp_c: float = 75.0,
    min_serving_temp_c: float = 57.0,
    wind_kmh: float = 0.0,
    rain_mm_hr: float = 0.0,
    traffic_multiplier: float = 1.0,
    parameters: CoolingParameters = DEFAULT_PARAMETERS,
) -> BatchSequenceResult:
    """Sequence batched delivery drops to minimize cold meals & total thermal loss (ETDF-PDPTW)."""
    if not orders:
        return BatchSequenceResult([], 0.0, 0.0, 0, 0, "empty")

    naive_seq = _nearest_neighbor_sequence(rider_lat, rider_lon, orders)
    _, _, _, naive_cold, _ = _evaluate_order_sequence(
        start_lat=rider_lat,
        start_lon=rider_lon,
        seq=naive_seq,
        ambient_c=ambient_c,
        initial_temp_c=initial_temp_c,
        min_serving_temp_c=min_serving_temp_c,
        wind_kmh=wind_kmh,
        rain_mm_hr=rain_mm_hr,
        traffic_multiplier=traffic_multiplier,
        parameters=parameters,
    )

    if len(orders) <= 6:
        candidates = list(itertools.permutations(orders))
        algo = "exact_thermal_pdptw"
    else:
        etdf = tuple(
            sorted(
                orders,
                key=lambda o: (
                    cold_cliff_minutes(
                        packaging_type=o.packaging_type,
                        food_category=o.food_category,
                        ambient_c=ambient_c,
                        initial_temp_c=initial_temp_c,
                        min_serving_temp_c=min_serving_temp_c,
                        wind_kmh=wind_kmh,
                        rain_mm_hr=rain_mm_hr,
                        parameters=parameters,
                    )
                    - o.already_elapsed_minutes
                ),
            )
        )
        candidates = [etdf, naive_seq]
        algo = "etdf_heuristic"

    best_tuple: tuple[list[BatchStopResult], float, float, int, float] | None = None
    best_key: tuple[int, float, float] | None = None

    for seq in candidates:
        evaluated = _evaluate_order_sequence(
            start_lat=rider_lat,
            start_lon=rider_lon,
            seq=seq,
            ambient_c=ambient_c,
            initial_temp_c=initial_temp_c,
            min_serving_temp_c=min_serving_temp_c,
            wind_kmh=wind_kmh,
            rain_mm_hr=rain_mm_hr,
            traffic_multiplier=traffic_multiplier,
            parameters=parameters,
        )
        _, total_km, _, cold_cnt, penalty = evaluated
        key = (cold_cnt, round(penalty, 4), total_km)
        if best_key is None or key < best_key:
            best_key = key
            best_tuple = evaluated

    if best_tuple is None:  # pragma: no cover
        return BatchSequenceResult([], 0.0, 0.0, 0, naive_cold, algo)

    stops, total_km, total_min, cold_cnt, _ = best_tuple
    return BatchSequenceResult(
        ordered_stops=stops,
        total_distance_km=total_km,
        total_duration_minutes=total_min,
        cold_orders_count=cold_cnt,
        naive_nearest_cold_orders_count=naive_cold,
        algorithm=algo,
    )


def _hungarian_min_cost(cost_matrix: list[list[float]]) -> list[tuple[int, int]]:
    """Exact O(n^3) Hungarian algorithm for rectangular min-cost assignment."""
    rows = len(cost_matrix)
    cols = len(cost_matrix[0]) if rows else 0
    if rows == 0 or cols == 0:
        return []

    transposed = rows > cols
    mat = (
        [[cost_matrix[r][c] for r in range(rows)] for c in range(cols)]
        if transposed
        else [list(row) for row in cost_matrix]
    )
    n, m = len(mat), len(mat[0])
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)

    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [math.inf] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = math.inf
            j1 = 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = mat[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    for j in range(1, m + 1):
        if p[j] > 0:
            r, c = (j - 1, p[j] - 1) if transposed else (p[j] - 1, j - 1)
            pairs.append((r, c))
    return sorted(pairs)


@dataclass(frozen=True)
class RiderCandidate:
    rider_id: str
    lat: float
    lon: float


@dataclass(frozen=True)
class DispatchOrder:
    order_id: str
    restaurant_lat: float
    restaurant_lon: float
    drop_lat: float
    drop_lon: float
    food_category: str
    packaging_type: str
    kitchen_prep_remaining_minutes: float = 0.0


@dataclass(frozen=True)
class RiderAssignment:
    rider_id: str
    order_id: str
    pickup_minutes: float
    transit_minutes: float
    counter_wait_minutes: float
    recommended_dispatch_delay_minutes: float
    predicted_arrival_temp_c: float
    thermal_cost_score: float


def assign_riders_min_cost(
    *,
    riders: list[RiderCandidate],
    orders: list[DispatchOrder],
    ambient_c: float = 28.0,
    initial_temp_c: float = 75.0,
    min_serving_temp_c: float = 57.0,
    wind_kmh: float = 0.0,
    rain_mm_hr: float = 0.0,
    traffic_multiplier: float = 1.0,
    parameters: CoolingParameters = DEFAULT_PARAMETERS,
) -> list[RiderAssignment]:
    """Globally assign riders to pending orders via Hungarian min-cost thermal matching."""
    if not riders or not orders:
        return []

    cost_matrix: list[list[float]] = []
    details: dict[tuple[int, int], RiderAssignment] = {}

    for r_idx, rider in enumerate(riders):
        row_costs: list[float] = []
        for o_idx, order in enumerate(orders):
            _, pickup_min = estimate_road_travel_minutes(
                rider.lat,
                rider.lon,
                order.restaurant_lat,
                order.restaurant_lon,
                rain_mm_hr=rain_mm_hr,
                traffic_multiplier=traffic_multiplier,
            )
            _, transit_min = estimate_road_travel_minutes(
                order.restaurant_lat,
                order.restaurant_lon,
                order.drop_lat,
                order.drop_lon,
                rain_mm_hr=rain_mm_hr,
                traffic_multiplier=traffic_multiplier,
            )
            jit = plan_just_in_time_dispatch(
                rider_to_restaurant_minutes=pickup_min,
                kitchen_prep_remaining_minutes=order.kitchen_prep_remaining_minutes,
            )
            exposure = jit.predicted_counter_wait_minutes + transit_min
            hl = effective_half_life_min(
                packaging_type=order.packaging_type,
                food_category=order.food_category,
                wind_kmh=wind_kmh,
                rain_mm_hr=rain_mm_hr,
                parameters=parameters,
            )
            arr_c = cooled_temperature_c(
                initial_c=initial_temp_c,
                ambient_c=ambient_c,
                minutes=exposure,
                half_life_min=hl,
            )
            cold_penalty = max(0.0, min_serving_temp_c - arr_c) * 8.0
            cost = round((initial_temp_c - arr_c) + cold_penalty + 0.25 * pickup_min, 3)
            row_costs.append(cost)
            details[(r_idx, o_idx)] = RiderAssignment(
                rider_id=rider.rider_id,
                order_id=order.order_id,
                pickup_minutes=pickup_min,
                transit_minutes=transit_min,
                counter_wait_minutes=jit.predicted_counter_wait_minutes,
                recommended_dispatch_delay_minutes=jit.recommended_dispatch_delay_minutes,
                predicted_arrival_temp_c=round(arr_c, 1),
                thermal_cost_score=cost,
            )
        cost_matrix.append(row_costs)

    matches = _hungarian_min_cost(cost_matrix)
    return [details[pair] for pair in matches]
