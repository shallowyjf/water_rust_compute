from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .models import GRAVITY, RHO_WATER, TransientEvent, TransientLink, TransientNetwork


@dataclass
class DeviceSpec:
    device_id: str
    event: TransientEvent
    link_id: str
    boundary: str
    kind: str


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _clamp01(value: float) -> float:
    return min(max(value, 0.0), 1.0)


def _points_curve(points: List[Dict[str, Any]], t_rel_s: float, value_key: str, default: float) -> float:
    parsed = []
    for point in points:
        if not isinstance(point, dict):
            continue
        parsed.append(
            (
                _as_float(point.get("time_s", point.get("t")), 0.0),
                _as_float(point.get(value_key, point.get("value", point.get("factor"))), default),
            )
        )
    if not parsed:
        return default
    parsed.sort(key=lambda item: item[0])
    if t_rel_s <= parsed[0][0]:
        return parsed[0][1]
    for left, right in zip(parsed, parsed[1:]):
        if left[0] <= t_rel_s <= right[0]:
            span = max(right[0] - left[0], 1.0e-12)
            ratio = (t_rel_s - left[0]) / span
            return left[1] + (right[1] - left[1]) * ratio
    return parsed[-1][1]


def _event_linear_value(
    event: TransientEvent,
    t_s: float,
    initial: float,
    final: float,
) -> float:
    if t_s < event.start_s:
        return initial
    if event.duration_s <= 0.0 or t_s >= event.start_s + event.duration_s:
        return final
    ratio = (t_s - event.start_s) / event.duration_s
    return initial + (final - initial) * ratio


def curve_value(
    event: TransientEvent,
    t_s: float,
    curve_key: str,
    initial: float,
    final: float,
    value_key: str,
) -> float:
    raw_curve = event.metadata.get(curve_key)
    if isinstance(raw_curve, list):
        return _points_curve(raw_curve, t_s - event.start_s, value_key, initial)
    if not isinstance(raw_curve, dict):
        if event.curve:
            return _points_curve(event.curve, t_s - event.start_s, "factor", initial)
        return _event_linear_value(event, t_s, initial, final)

    mode = str(raw_curve.get("mode", "linear")).strip().lower()
    points = raw_curve.get("points")
    if isinstance(points, list):
        return _points_curve(points, t_s - event.start_s, value_key, initial)

    initial = _as_float(raw_curve.get(f"initial_{value_key}", raw_curve.get("initial", initial)), initial)
    final = _as_float(raw_curve.get(f"final_{value_key}", raw_curve.get("final", final)), final)
    if mode in {"linear", "ramp"}:
        return _event_linear_value(event, t_s, initial, final)
    if mode in {"instant", "step"}:
        return initial if t_s < event.start_s else final
    if mode == "quick_open":
        if t_s < event.start_s:
            return initial
        if event.duration_s <= 0.0 or t_s >= event.start_s + event.duration_s:
            return final
        ratio = (t_s - event.start_s) / event.duration_s
        shaped = math.sqrt(max(ratio, 0.0))
        return initial + (final - initial) * shaped
    if mode == "equal_percentage":
        if t_s < event.start_s:
            return initial
        if event.duration_s <= 0.0 or t_s >= event.start_s + event.duration_s:
            return final
        ratio = (t_s - event.start_s) / event.duration_s
        rangeability = max(_as_float(raw_curve.get("rangeability"), 50.0), 1.01)
        shaped = (math.pow(rangeability, ratio) - 1.0) / (rangeability - 1.0)
        return initial + (final - initial) * shaped
    if mode == "exponential_decay":
        if t_s < event.start_s:
            return initial
        tau = max(_as_float(raw_curve.get("inertia_time_s", raw_curve.get("tau_s")), event.duration_s), 1.0e-9)
        elapsed = t_s - event.start_s
        value = final + (initial - final) * math.exp(-elapsed / tau)
        if event.duration_s > 0.0 and t_s >= event.start_s + event.duration_s:
            return final
        return value
    return _event_linear_value(event, t_s, initial, final)


def default_initial_opening(event: TransientEvent) -> float:
    if event.initial_factor is not None:
        return _as_float(event.initial_factor, 1.0)
    if event.type == "valve_open":
        return _as_float(event.metadata.get("initial_opening"), 0.0)
    return _as_float(event.metadata.get("initial_opening"), 1.0)


def default_final_opening(event: TransientEvent) -> float:
    if event.final_factor is not None:
        return _as_float(event.final_factor, 0.0)
    if event.type == "valve_open":
        return _as_float(event.metadata.get("final_opening"), 1.0)
    return _as_float(event.metadata.get("final_opening"), 0.0)


def valve_opening(event: TransientEvent, t_s: float) -> float:
    return _clamp01(
        curve_value(
            event=event,
            t_s=t_s,
            curve_key="opening_curve",
            initial=default_initial_opening(event),
            final=default_final_opening(event),
            value_key="opening",
        )
    )


def valve_conductance_factor(event: TransientEvent, t_s: float) -> Tuple[float, float]:
    opening = valve_opening(event, t_s)
    loss_curve = event.metadata.get("loss_curve")
    mode = "default_gate_valve"
    min_factor = 1.0e-4
    if isinstance(loss_curve, dict):
        mode = str(loss_curve.get("mode", mode)).strip().lower()
        min_factor = max(_as_float(loss_curve.get("min_conductance_factor"), min_factor), 1.0e-8)
        points = loss_curve.get("points")
        if isinstance(points, list):
            pairs = []
            for point in points:
                if not isinstance(point, dict):
                    continue
                pairs.append(
                    (
                        _as_float(point.get("opening"), 0.0),
                        _as_float(point.get("conductance_factor", point.get("cv_factor")), 0.0),
                    )
                )
            pairs.sort(key=lambda item: item[0])
            if pairs:
                if opening <= pairs[0][0]:
                    return opening, max(pairs[0][1], min_factor)
                for left, right in zip(pairs, pairs[1:]):
                    if left[0] <= opening <= right[0]:
                        span = max(right[0] - left[0], 1.0e-12)
                        ratio = (opening - left[0]) / span
                        value = left[1] + (right[1] - left[1]) * ratio
                        return opening, max(value, min_factor)
                return opening, max(pairs[-1][1], min_factor)

    if mode in {"linear", "linear_cv"}:
        value = opening
    elif mode == "equal_percentage":
        rangeability = 50.0
        if isinstance(loss_curve, dict):
            rangeability = max(_as_float(loss_curve.get("rangeability"), rangeability), 1.01)
        value = (math.pow(rangeability, opening) - 1.0) / (rangeability - 1.0)
    elif mode in {"quick_open", "ball_valve"}:
        value = math.sqrt(opening)
    else:
        value = math.pow(opening, 1.8)
    return opening, max(value, min_factor)


def valve_loss_coefficient(event: TransientEvent, t_s: float) -> Tuple[float, float, float]:
    opening, conductance = valve_conductance_factor(event, t_s)
    raw = event.metadata.get("loss_curve")
    full_open_k = 0.2
    max_k = 1.0e8
    if isinstance(raw, dict):
        full_open_k = max(_as_float(raw.get("full_open_k", raw.get("k_full")), full_open_k), 0.0)
        max_k = max(_as_float(raw.get("max_k", raw.get("closed_k")), max_k), full_open_k)
        points = raw.get("k_points")
        if isinstance(points, list):
            pairs = []
            for point in points:
                if not isinstance(point, dict):
                    continue
                pairs.append((_as_float(point.get("opening"), 0.0), _as_float(point.get("k"), max_k)))
            pairs.sort(key=lambda item: item[0])
            if pairs:
                if opening <= pairs[0][0]:
                    return opening, conductance, min(max(pairs[0][1], full_open_k), max_k)
                for left, right in zip(pairs, pairs[1:]):
                    if left[0] <= opening <= right[0]:
                        span = max(right[0] - left[0], 1.0e-12)
                        ratio = (opening - left[0]) / span
                        value = left[1] + (right[1] - left[1]) * ratio
                        return opening, conductance, min(max(value, full_open_k), max_k)
                return opening, conductance, min(max(pairs[-1][1], full_open_k), max_k)
    k = full_open_k / max(conductance * conductance, 1.0e-12)
    return opening, conductance, min(max(k, full_open_k), max_k)


def solve_terminal_valve_boundary(
    characteristic_head_m: float,
    b: float,
    area_m2: float,
    external_head_m: float,
    loss_coefficient: float,
    endpoint: str,
) -> Tuple[float, float]:
    """Solve an endpoint valve relation against a fixed external head.

    For an end endpoint, the pipe characteristic is H = C - BQ.
    For a start endpoint, the pipe characteristic is H = C + BQ.
    The valve loss is H_pipe - H_ext = K Q|Q|/(2gA^2) for end flow and
    H_ext - H_pipe = K Q|Q|/(2gA^2) for start flow.
    """
    m = max(loss_coefficient, 0.0) / (2.0 * GRAVITY * max(area_m2 * area_m2, 1.0e-18))
    sign = -1.0 if endpoint == "end" else 1.0
    if endpoint == "end":
        q = (characteristic_head_m - external_head_m) / max(b, 1.0e-12)
    else:
        q = (external_head_m - characteristic_head_m) / max(b, 1.0e-12)
    for _ in range(30):
        pipe_head = characteristic_head_m + sign * b * q
        if endpoint == "end":
            residual = pipe_head - external_head_m - m * q * abs(q)
            derivative = sign * b - 2.0 * m * abs(q)
        else:
            residual = external_head_m - pipe_head - m * q * abs(q)
            derivative = -sign * b - 2.0 * m * abs(q)
        if abs(derivative) <= 1.0e-12:
            break
        step = residual / derivative
        q -= step
        if abs(step) <= 1.0e-10:
            break
    pipe_head = characteristic_head_m + sign * b * q
    return q, pipe_head


def default_initial_speed(event: TransientEvent) -> float:
    if event.initial_factor is not None:
        return _as_float(event.initial_factor, 1.0)
    if event.type == "pump_start":
        return _as_float(event.metadata.get("initial_speed_ratio"), 0.0)
    return _as_float(event.metadata.get("initial_speed_ratio"), 1.0)


def default_final_speed(event: TransientEvent) -> float:
    if event.final_factor is not None:
        return _as_float(event.final_factor, 0.0)
    if event.type == "pump_start":
        return _as_float(event.metadata.get("final_speed_ratio"), 1.0)
    return _as_float(event.metadata.get("final_speed_ratio"), 0.0)


def pump_speed_ratio(event: TransientEvent, t_s: float) -> float:
    return _clamp01(
        curve_value(
            event=event,
            t_s=t_s,
            curve_key="speed_curve",
            initial=default_initial_speed(event),
            final=default_final_speed(event),
            value_key="speed_ratio",
        )
    )


def pump_dynamic_speed_ratio(
    event: TransientEvent,
    previous_speed_ratio: float,
    previous_flow_m3s: float,
    dt_s: float,
    link: TransientLink,
) -> float:
    speed_curve = event.metadata.get("speed_curve")
    if not isinstance(speed_curve, dict) or str(speed_curve.get("mode", "")).strip().lower() != "dynamic_inertia":
        return previous_speed_ratio
    inertia_time_s = max(_as_float(speed_curve.get("inertia_time_s"), event.duration_s or 1.0), 1.0e-9)
    final_speed = _clamp01(_as_float(speed_curve.get("final_speed_ratio"), default_final_speed(event)))
    initial_speed = _clamp01(_as_float(speed_curve.get("initial_speed_ratio"), default_initial_speed(event)))
    if previous_speed_ratio <= 0.0 and event.type == "pump_start":
        previous_speed_ratio = initial_speed
    nominal_flow = max(abs(_as_float(event.metadata.get("nominal_flow_m3s"), link.initial_flow_m3s)), 1.0e-9)
    hydraulic_load = min(abs(previous_flow_m3s) / nominal_flow, 3.0)
    if event.type == "pump_trip":
        decay = (0.35 + 0.65 * hydraulic_load) * dt_s / inertia_time_s
        return max(final_speed, previous_speed_ratio - decay)
    motor_ramp = max(_as_float(speed_curve.get("motor_ramp_time_s"), event.duration_s or inertia_time_s), 1.0e-9)
    rise = dt_s / motor_ramp
    load_drag = 0.15 * hydraulic_load * dt_s / inertia_time_s
    return min(final_speed, max(0.0, previous_speed_ratio + rise - load_drag))


def _pump_curve_points(event: TransientEvent) -> List[Tuple[float, float]]:
    raw = event.metadata.get("pump_curve")
    if not isinstance(raw, dict):
        return []
    points = raw.get("points")
    if not isinstance(points, list):
        return []
    parsed = []
    for point in points:
        if not isinstance(point, dict):
            continue
        parsed.append((_as_float(point.get("flow_m3s"), 0.0), _as_float(point.get("head_m"), 0.0)))
    parsed.sort(key=lambda item: item[0])
    return parsed


def pump_head_m(event: TransientEvent, flow_m3s: float, speed_ratio: float, initial_head_gain_m: float) -> float:
    speed = max(speed_ratio, 0.0)
    if speed <= 1.0e-9:
        return 0.0
    points = _pump_curve_points(event)
    if not points:
        return max(initial_head_gain_m, 0.0) * speed * speed
    q_base = abs(flow_m3s) / speed
    if q_base <= points[0][0]:
        base_head = points[0][1]
    else:
        base_head = points[-1][1]
        for left, right in zip(points, points[1:]):
            if left[0] <= q_base <= right[0]:
                span = max(right[0] - left[0], 1.0e-12)
                ratio = (q_base - left[0]) / span
                base_head = left[1] + (right[1] - left[1]) * ratio
                break
    return max(base_head, 0.0) * speed * speed


def check_valve_closed(event: TransientEvent, proposed_flow_m3s: float, previous_flow_m3s: float, t_s: float) -> bool:
    raw = event.metadata.get("check_valve")
    if not isinstance(raw, dict):
        return False
    mode = str(raw.get("mode", "none")).strip().lower()
    if mode in {"", "none"}:
        return False
    if mode == "instant_close":
        return t_s >= event.start_s
    if mode == "reverse_flow_close":
        reverse_threshold = -abs(_as_float(raw.get("reverse_flow_threshold_m3s"), 1.0e-9))
        return proposed_flow_m3s <= reverse_threshold or previous_flow_m3s <= reverse_threshold
    return False


def pump_forced_flow_m3s(
    event: TransientEvent,
    link: TransientLink,
    previous_flow_m3s: float,
    t_s: float,
    previous_speed_ratio: Optional[float] = None,
    dt_s: float = 0.0,
) -> Tuple[float, float, bool]:
    raw_curve = event.metadata.get("speed_curve")
    if (
        isinstance(raw_curve, dict)
        and str(raw_curve.get("mode", "")).strip().lower() == "dynamic_inertia"
        and previous_speed_ratio is not None
    ):
        speed = pump_dynamic_speed_ratio(event, previous_speed_ratio, previous_flow_m3s, dt_s, link)
    else:
        speed = pump_speed_ratio(event, t_s)
    nominal = _as_float(event.metadata.get("nominal_flow_m3s"), link.initial_flow_m3s)
    proposed = nominal * speed
    closed = check_valve_closed(event, proposed, previous_flow_m3s, t_s)
    if closed:
        proposed = 0.0
    return proposed, speed, closed


def build_device_specs(
    network: TransientNetwork,
    events: Iterable[TransientEvent],
    match_link_ids: Callable[[TransientNetwork, str], List[str]],
    event_boundary: Callable[[TransientEvent, TransientLink], str],
) -> List[DeviceSpec]:
    specs: List[DeviceSpec] = []
    counters: Dict[str, int] = {}
    for event in events:
        link_ids = match_link_ids(network, event.target)
        if not link_ids:
            raise ValueError(f"transient event target not found: {event.target}")
        for link_id in link_ids:
            link = network.links[link_id]
            boundary = event_boundary(event, link)
            counters[event.type] = counters.get(event.type, 0) + 1
            device_id = str(event.metadata.get("device_id") or f"{event.type}:{link_id}:{counters[event.type]}")
            specs.append(
                DeviceSpec(
                    device_id=device_id,
                    event=event,
                    link_id=link_id,
                    boundary=boundary,
                    kind="valve" if event.type.startswith("valve_") else "pump",
                )
            )
    return specs


def device_row(
    spec: DeviceSpec,
    link: TransientLink,
    t_s: float,
    flow_m3s: float,
    head_start_m: float,
    head_end_m: float,
    pressure_start_pa: float,
    pressure_end_pa: float,
    check_valve_is_closed: bool = False,
    speed_ratio_override: Optional[float] = None,
) -> Dict[str, Any]:
    opening = None
    conductance = None
    loss_coefficient = None
    speed_ratio = None
    head_gain = None
    if spec.kind == "valve":
        opening, conductance, loss_coefficient = valve_loss_coefficient(spec.event, t_s)
    else:
        speed_ratio = speed_ratio_override if speed_ratio_override is not None else pump_speed_ratio(spec.event, t_s)
        head_gain = pump_head_m(spec.event, flow_m3s, speed_ratio, head_end_m - head_start_m)
    return {
        "time_s": t_s,
        "device_id": spec.device_id,
        "event_type": spec.event.type,
        "kind": spec.kind,
        "link_id": spec.link_id,
        "tp_id": link.tp_id,
        "boundary": spec.boundary,
        "opening": opening,
        "conductance_factor": conductance,
        "loss_coefficient": loss_coefficient,
        "speed_ratio": speed_ratio,
        "pump_head_m": head_gain,
        "flow_m3s": flow_m3s,
        "head_start_m": head_start_m,
        "head_end_m": head_end_m,
        "pressure_start_pa": pressure_start_pa,
        "pressure_end_pa": pressure_end_pa,
        "check_valve_closed": bool(check_valve_is_closed),
        "reverse_flow": flow_m3s < 0.0,
    }


def device_envelopes(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["device_id"]), []).append(row)
    envelopes: List[Dict[str, Any]] = []
    for device_id, items in grouped.items():
        max_dp = max(items, key=lambda r: abs(_as_float(r.get("pressure_start_pa")) - _as_float(r.get("pressure_end_pa"))))
        min_flow = min(items, key=lambda r: _as_float(r.get("flow_m3s")))
        max_flow = max(items, key=lambda r: _as_float(r.get("flow_m3s")))
        closed_rows = [r for r in items if r.get("check_valve_closed")]
        envelopes.append(
            {
                "device_id": device_id,
                "event_type": items[0].get("event_type"),
                "kind": items[0].get("kind"),
                "link_id": items[0].get("link_id"),
                "tp_id": items[0].get("tp_id"),
                "min_flow_m3s": min_flow.get("flow_m3s"),
                "min_flow_time_s": min_flow.get("time_s"),
                "max_flow_m3s": max_flow.get("flow_m3s"),
                "max_flow_time_s": max_flow.get("time_s"),
                "max_abs_dp_pa": abs(_as_float(max_dp.get("pressure_start_pa")) - _as_float(max_dp.get("pressure_end_pa"))),
                "max_abs_dp_time_s": max_dp.get("time_s"),
                "check_valve_closed_time_s": closed_rows[0].get("time_s") if closed_rows else None,
            }
        )
    return envelopes


def engineering_checks(
    events: Iterable[TransientEvent],
    device_rows: List[Dict[str, Any]],
    node_envelopes: List[Dict[str, Any]],
    vapor_pressure_pa: float,
) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []
    for event in events:
        if event.type in {"valve_close", "valve_open"}:
            duration = max(event.duration_s, 0.0)
            if duration <= 1.0 and event.type == "valve_close":
                checks.append(
                    {
                        "type": "fast_valve_closure",
                        "severity": "warning",
                        "target": event.target,
                        "duration_s": duration,
                        "message": "Valve closure is very fast; pressure surge risk is high.",
                    }
                )
        if event.type in {"pump_trip", "pump_start"}:
            speed_curve = event.metadata.get("speed_curve")
            inertia = None
            if isinstance(speed_curve, dict):
                inertia = speed_curve.get("inertia_time_s")
            if event.type == "pump_trip" and _as_float(inertia, event.duration_s) <= 1.0:
                checks.append(
                    {
                        "type": "fast_pump_trip",
                        "severity": "warning",
                        "target": event.target,
                        "inertia_time_s": _as_float(inertia, event.duration_s),
                        "message": "Pump speed decays quickly; downsurge risk is high.",
                    }
                )
    reverse_rows = [row for row in device_rows if row.get("reverse_flow")]
    if reverse_rows:
        first = reverse_rows[0]
        checks.append(
            {
                "type": "reverse_flow",
                "severity": "warning",
                "device_id": first.get("device_id"),
                "time_s": first.get("time_s"),
                "message": "Reverse flow occurred at a monitored device.",
            }
        )
    vapor_risk_threshold_pa = vapor_pressure_pa + 1.0e-6
    low_nodes = [env for env in node_envelopes if _as_float(env.get("min_pressure_pa")) <= vapor_risk_threshold_pa]
    if low_nodes:
        worst = min(low_nodes, key=lambda item: _as_float(item.get("min_pressure_pa")))
        checks.append(
            {
                "type": "vapor_pressure_risk",
                "severity": "critical",
                "node_id": worst.get("node_id"),
                "min_pressure_pa": worst.get("min_pressure_pa"),
                "time_s": worst.get("min_pressure_time_s"),
                "message": "Minimum pressure is below or near vapor pressure threshold.",
            }
        )
    return checks
