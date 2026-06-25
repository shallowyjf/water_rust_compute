from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .devices import (
    build_device_specs,
    device_envelopes,
    device_row,
    engineering_checks,
    pump_forced_flow_m3s,
    valve_conductance_factor,
    valve_loss_coefficient,
    solve_terminal_valve_boundary,
)
from .models import (
    ATM_PRESSURE_PA,
    DEFAULT_VAPOR_PRESSURE_PA,
    GRAVITY,
    LinkRuntime,
    RHO_WATER,
    TransientEvent,
    TransientLink,
    TransientNetwork,
)
from .protection import (
    ProtectionDeviceSpec,
    build_protection_specs,
    head_limit_for_device,
    initial_protection_states,
    protection_envelopes,
    protection_flow_leave_m3s,
    protection_row,
    protection_summary,
    update_protection_state,
)
from .validation import evaluate_validation, validation_summary


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except Exception:
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
    return default


def _head_to_abs_pressure_pa(head_m: float, elevation_m: float) -> float:
    return ATM_PRESSURE_PA + (head_m - elevation_m) * RHO_WATER * GRAVITY


def _vapor_head_m(vapor_pressure_pa: float, elevation_m: float) -> float:
    return elevation_m + (vapor_pressure_pa - ATM_PRESSURE_PA) / (RHO_WATER * GRAVITY)


def _event_target(event: Dict[str, Any]) -> str:
    for key in ("target", "target_link_id", "link_id", "tp_id", "target_tp_id", "device_id"):
        value = event.get(key)
        if value is not None:
            return str(value)
    raise ValueError(f"transient event missing target/link_id/tp_id: {event}")


def _parse_events(raw_events: Iterable[Dict[str, Any]]) -> List[TransientEvent]:
    parsed: List[TransientEvent] = []
    for raw in raw_events:
        event_type = str(raw.get("type", "")).strip().lower()
        if event_type not in {"valve_close", "valve_open", "pump_trip", "pump_start"}:
            raise ValueError(f"unsupported transient event type: {event_type!r}")
        curve = raw.get("curve")
        parsed_curve: Optional[List[Dict[str, float]]] = None
        if isinstance(curve, list):
            parsed_curve = []
            for point in curve:
                if not isinstance(point, dict):
                    continue
                parsed_curve.append(
                    {
                        "time_s": _as_float(point.get("time_s", point.get("t")), 0.0),
                        "factor": _as_float(point.get("factor", point.get("value")), 1.0),
                    }
                )
            parsed_curve.sort(key=lambda item: item["time_s"])
        parsed.append(
            TransientEvent(
                type=event_type,
                target=_event_target(raw),
                start_s=_as_float(raw.get("start_s", raw.get("start_time_s")), 0.0),
                duration_s=max(_as_float(raw.get("duration_s"), 0.0), 0.0),
                final_factor=raw.get("final_factor", raw.get("final_opening")),
                initial_factor=raw.get("initial_factor", raw.get("initial_opening")),
                boundary=str(raw.get("boundary", "auto")).strip().lower() or "auto",
                curve=parsed_curve,
                metadata=dict(raw),
            )
        )
    return parsed


def _default_final_factor(event_type: str) -> float:
    if event_type == "valve_close":
        return 0.0
    if event_type == "pump_trip":
        return 0.05
    return 1.0


def _default_initial_factor(event_type: str) -> float:
    if event_type in {"valve_open", "pump_start"}:
        return 0.05 if event_type == "pump_start" else 0.0
    return 1.0


def _event_factor(event: TransientEvent, t_s: float) -> float:
    if event.curve:
        relative = t_s - event.start_s
        if relative <= event.curve[0]["time_s"]:
            return max(event.curve[0]["factor"], 0.0)
        for left, right in zip(event.curve, event.curve[1:]):
            if left["time_s"] <= relative <= right["time_s"]:
                span = max(right["time_s"] - left["time_s"], 1.0e-12)
                ratio = (relative - left["time_s"]) / span
                value = left["factor"] + (right["factor"] - left["factor"]) * ratio
                return max(value, 0.0)
        return max(event.curve[-1]["factor"], 0.0)

    initial = (
        float(event.initial_factor)
        if event.initial_factor is not None
        else _default_initial_factor(event.type)
    )
    final = (
        float(event.final_factor)
        if event.final_factor is not None
        else _default_final_factor(event.type)
    )
    if t_s < event.start_s:
        return max(initial, 0.0)
    if event.duration_s <= 0.0:
        return max(final, 0.0)
    if t_s >= event.start_s + event.duration_s:
        return max(final, 0.0)
    ratio = (t_s - event.start_s) / event.duration_s
    return max(initial + (final - initial) * ratio, 0.0)


def _event_boundary(event: TransientEvent, link: TransientLink) -> str:
    if event.boundary in {"start", "end"}:
        return event.boundary
    if event.type in {"valve_close", "valve_open"}:
        return "end"
    if link.kind == "pump" or event.type in {"pump_trip", "pump_start"}:
        return "end"
    return "end"


def _event_forces_endpoint(event: TransientEvent) -> bool:
    return event.type in {"pump_trip", "pump_start"}


def _match_link_ids(network: TransientNetwork, target: str) -> List[str]:
    matches = []
    for link_id, link in network.links.items():
        if target == link_id or target == str(link.tp_id) or target == str(link.name):
            matches.append(link_id)
    return matches


def _build_runtime(
    network: TransientNetwork,
    dt_s: float,
    max_segments_per_link: int,
) -> Dict[str, LinkRuntime]:
    runtime: Dict[str, LinkRuntime] = {}
    for link_id, link in network.links.items():
        if link.length_m <= 0.0 or link.diameter_m <= 0.0:
            raise ValueError(f"invalid transient link geometry for {link_id}")
        raw_segments = max(1, int(round(link.length_m / max(link.wave_speed_mps * dt_s, 1.0e-12))))
        segment_count = min(max(raw_segments, 1), max_segments_per_link)
        dx_m = link.length_m / segment_count
        effective_wave_speed = dx_m / dt_s
        area = link.area_m2
        b = effective_wave_speed / (GRAVITY * area)
        r = max(link.friction_factor, 0.0) * dx_m / (2.0 * GRAVITY * link.diameter_m * area * area)
        h = [
            link.initial_head_start_m
            + (link.initial_head_end_m - link.initial_head_start_m) * i / segment_count
            for i in range(segment_count + 1)
        ]
        q = [link.initial_flow_m3s for _ in range(segment_count + 1)]
        runtime[link_id] = LinkRuntime(
            link=link,
            segment_count=segment_count,
            dx_m=dx_m,
            effective_wave_speed_mps=effective_wave_speed,
            nominal_cfl=link.wave_speed_mps / effective_wave_speed,
            b=b,
            r=r,
            h=h,
            q=q,
            q_left=list(q),
            q_right=list(q),
            cavity_volume_m3=[0.0 for _ in range(segment_count + 1)],
            cavity_active=[False for _ in range(segment_count + 1)],
        )
    return runtime


def _auto_dt(network: TransientNetwork, transient_cfg: Dict[str, Any]) -> float:
    configured = transient_cfg.get("dt_s")
    if configured is not None:
        dt = _as_float(configured, 0.0)
        if dt <= 0.0:
            raise ValueError("calculate_config.transient.dt_s must be > 0")
        return dt
    travel_times = [
        link.length_m / max(link.wave_speed_mps, 1.0e-12)
        for link in network.links.values()
        if link.length_m > 0.0
    ]
    if not travel_times:
        raise ValueError("transient network has no links")
    travel_times.sort()
    median = travel_times[len(travel_times) // 2]
    return max(min(median, 0.25), 0.01)


def _event_maps(
    network: TransientNetwork,
    events: List[TransientEvent],
) -> Tuple[Dict[str, List[TransientEvent]], Dict[Tuple[str, str], List[TransientEvent]]]:
    link_events: Dict[str, List[TransientEvent]] = {}
    endpoint_events: Dict[Tuple[str, str], List[TransientEvent]] = {}
    for event in events:
        link_ids = _match_link_ids(network, event.target)
        if not link_ids:
            raise ValueError(f"transient event target not found: {event.target}")
        for link_id in link_ids:
            link = network.links[link_id]
            if _event_forces_endpoint(event):
                endpoint = _event_boundary(event, link)
                endpoint_events.setdefault((link_id, endpoint), []).append(event)
            else:
                link_events.setdefault(link_id, []).append(event)
    return link_events, endpoint_events


def _combined_factor(events: Iterable[TransientEvent], t_s: float) -> float:
    factor = 1.0
    for event in events:
        factor *= _event_factor(event, t_s)
    return min(max(factor, 0.0), 1.0)


def _initial_envelopes(network: TransientNetwork, runtime: Dict[str, LinkRuntime]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    node_env: Dict[str, Any] = {}
    link_env: Dict[str, Any] = {}
    node_heads: Dict[str, List[float]] = {node_id: [] for node_id in network.nodes}
    for rt in runtime.values():
        node_heads.setdefault(rt.link.start_node, []).append(rt.h[0])
        node_heads.setdefault(rt.link.end_node, []).append(rt.h[-1])
    for node_id, node in network.nodes.items():
        head = sum(node_heads.get(node_id, [node.elevation_m])) / max(len(node_heads.get(node_id, [])), 1)
        pressure = _head_to_abs_pressure_pa(head, node.elevation_m)
        node_env[node_id] = {
            "node_id": node_id,
            "tp_id": node.tp_id,
            "min_head_m": head,
            "min_head_time_s": 0.0,
            "max_head_m": head,
            "max_head_time_s": 0.0,
            "min_pressure_pa": pressure,
            "min_pressure_time_s": 0.0,
            "max_pressure_pa": pressure,
            "max_pressure_time_s": 0.0,
        }
    for link_id, rt in runtime.items():
        velocity = rt.q[0] / rt.link.area_m2
        p_start = _head_to_abs_pressure_pa(rt.h[0], network.nodes[rt.link.start_node].elevation_m)
        p_end = _head_to_abs_pressure_pa(rt.h[-1], network.nodes[rt.link.end_node].elevation_m)
        link_env[link_id] = {
            "link_id": link_id,
            "tp_id": rt.link.tp_id,
            "kind": rt.link.kind,
            "min_flow_m3s": rt.q[0],
            "min_flow_time_s": 0.0,
            "max_flow_m3s": rt.q[0],
            "max_flow_time_s": 0.0,
            "min_velocity_mps": velocity,
            "min_velocity_time_s": 0.0,
            "max_velocity_mps": velocity,
            "max_velocity_time_s": 0.0,
            "min_start_pressure_pa": p_start,
            "max_start_pressure_pa": p_start,
            "min_end_pressure_pa": p_end,
            "max_end_pressure_pa": p_end,
        }
    return node_env, link_env


def _update_envelopes(
    network: TransientNetwork,
    runtime: Dict[str, LinkRuntime],
    t_s: float,
    node_env: Dict[str, Any],
    link_env: Dict[str, Any],
) -> None:
    node_samples: Dict[str, List[float]] = {node_id: [] for node_id in network.nodes}
    for rt in runtime.values():
        node_samples.setdefault(rt.link.start_node, []).append(rt.h[0])
        node_samples.setdefault(rt.link.end_node, []).append(rt.h[-1])
    for node_id, samples in node_samples.items():
        if not samples:
            continue
        head = sum(samples) / len(samples)
        node = network.nodes[node_id]
        pressure = _head_to_abs_pressure_pa(head, node.elevation_m)
        env = node_env[node_id]
        if head < env["min_head_m"]:
            env["min_head_m"] = head
            env["min_head_time_s"] = t_s
        if head > env["max_head_m"]:
            env["max_head_m"] = head
            env["max_head_time_s"] = t_s
        if pressure < env["min_pressure_pa"]:
            env["min_pressure_pa"] = pressure
            env["min_pressure_time_s"] = t_s
        if pressure > env["max_pressure_pa"]:
            env["max_pressure_pa"] = pressure
            env["max_pressure_time_s"] = t_s

    for link_id, rt in runtime.items():
        env = link_env[link_id]
        q_mid = rt.q[len(rt.q) // 2]
        velocity = q_mid / rt.link.area_m2
        p_start = _head_to_abs_pressure_pa(rt.h[0], network.nodes[rt.link.start_node].elevation_m)
        p_end = _head_to_abs_pressure_pa(rt.h[-1], network.nodes[rt.link.end_node].elevation_m)
        if q_mid < env["min_flow_m3s"]:
            env["min_flow_m3s"] = q_mid
            env["min_flow_time_s"] = t_s
        if q_mid > env["max_flow_m3s"]:
            env["max_flow_m3s"] = q_mid
            env["max_flow_time_s"] = t_s
        if velocity < env["min_velocity_mps"]:
            env["min_velocity_mps"] = velocity
            env["min_velocity_time_s"] = t_s
        if velocity > env["max_velocity_mps"]:
            env["max_velocity_mps"] = velocity
            env["max_velocity_time_s"] = t_s
        env["min_start_pressure_pa"] = min(env["min_start_pressure_pa"], p_start)
        env["max_start_pressure_pa"] = max(env["max_start_pressure_pa"], p_start)
        env["min_end_pressure_pa"] = min(env["min_end_pressure_pa"], p_end)
        env["max_end_pressure_pa"] = max(env["max_end_pressure_pa"], p_end)


def _monitor_ids(raw_output: Dict[str, Any], network: TransientNetwork, events: List[TransientEvent]) -> Tuple[List[str], List[str]]:
    raw_nodes = raw_output.get("monitor_nodes") or raw_output.get("nodes") or []
    raw_links = raw_output.get("monitor_links") or raw_output.get("links") or []
    node_ids = [str(item) for item in raw_nodes if str(item) in network.nodes]
    link_ids = [str(item) for item in raw_links if str(item) in network.links]
    if not link_ids:
        targets = []
        for event in events:
            targets.extend(_match_link_ids(network, event.target))
        link_ids = sorted(set(targets))[:20]
    if not node_ids:
        for link_id in link_ids[:20]:
            link = network.links[link_id]
            node_ids.extend([link.start_node, link.end_node])
        node_ids = sorted(set(node_ids))[:40]
    return node_ids, link_ids


def _write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({name: row.get(name) for name in fieldnames})


def _record_timeseries(
    network: TransientNetwork,
    runtime: Dict[str, LinkRuntime],
    t_s: float,
    monitor_nodes: List[str],
    monitor_links: List[str],
    node_rows: List[Dict[str, Any]],
    link_rows: List[Dict[str, Any]],
) -> None:
    node_heads: Dict[str, List[float]] = {node_id: [] for node_id in monitor_nodes}
    for link_id in monitor_links:
        rt = runtime.get(link_id)
        if rt is None:
            continue
        if rt.link.start_node in node_heads:
            node_heads[rt.link.start_node].append(rt.h[0])
        if rt.link.end_node in node_heads:
            node_heads[rt.link.end_node].append(rt.h[-1])
    for node_id, samples in node_heads.items():
        if not samples:
            continue
        node = network.nodes[node_id]
        head = sum(samples) / len(samples)
        node_rows.append(
            {
                "time_s": t_s,
                "node_id": node_id,
                "tp_id": node.tp_id,
                "head_m": head,
                "pressure_pa": _head_to_abs_pressure_pa(head, node.elevation_m),
            }
        )
    for link_id in monitor_links:
        rt = runtime.get(link_id)
        if rt is None:
            continue
        q_mid = rt.q[len(rt.q) // 2]
        link_rows.append(
            {
                "time_s": t_s,
                "link_id": link_id,
                "tp_id": rt.link.tp_id,
                "kind": rt.link.kind,
                "flow_m3s": q_mid,
                "velocity_mps": q_mid / rt.link.area_m2,
                "head_start_m": rt.h[0],
                "head_end_m": rt.h[-1],
                "pressure_start_pa": _head_to_abs_pressure_pa(
                    rt.h[0], network.nodes[rt.link.start_node].elevation_m
                ),
                "pressure_end_pa": _head_to_abs_pressure_pa(
                    rt.h[-1], network.nodes[rt.link.end_node].elevation_m
                ),
            }
        )


def _record_profiles(
    network: TransientNetwork,
    runtime: Dict[str, LinkRuntime],
    t_s: float,
    profile_links: List[str],
    rows: List[Dict[str, Any]],
) -> None:
    for link_id in profile_links:
        rt = runtime.get(link_id)
        if rt is None:
            continue
        for idx, (head, flow) in enumerate(zip(rt.h, rt.q)):
            x_m = rt.dx_m * idx
            rows.append(
                {
                    "time_s": t_s,
                    "link_id": link_id,
                    "tp_id": rt.link.tp_id,
                    "x_m": x_m,
                    "head_m": head,
                    "flow_m3s": flow,
                    "velocity_mps": flow / rt.link.area_m2,
                }
            )


def _cavity_volume_at_fraction(
    old_volume_m3: float,
    old_rate_m3s: float,
    new_rate_m3s: float,
    dt_s: float,
    fraction: float,
) -> float:
    rate_change = new_rate_m3s - old_rate_m3s
    return old_volume_m3 + dt_s * (
        old_rate_m3s * fraction + 0.5 * rate_change * fraction * fraction
    )


def _collapse_fraction(
    old_volume_m3: float,
    old_rate_m3s: float,
    new_rate_m3s: float,
    dt_s: float,
) -> float:
    if old_volume_m3 <= 0.0:
        return 0.0
    if _cavity_volume_at_fraction(old_volume_m3, old_rate_m3s, new_rate_m3s, dt_s, 1.0) > 0.0:
        return 1.0
    low = 0.0
    high = 1.0
    for _ in range(60):
        mid = 0.5 * (low + high)
        if _cavity_volume_at_fraction(old_volume_m3, old_rate_m3s, new_rate_m3s, dt_s, mid) > 0.0:
            low = mid
        else:
            high = mid
    return high


def _rejoin_config(cavitation_cfg: Dict[str, Any]) -> Dict[str, Any]:
    nested = cavitation_cfg.get("rejoin")
    rejoin = nested if isinstance(nested, dict) else {}
    raw_model = str(
        rejoin.get(
            "model",
            cavitation_cfg.get("rejoin_model", cavitation_cfg.get("collapse_rejoin_model", "blend")),
        )
    ).strip().lower()
    aliases = {
        "": "blend",
        "default": "blend",
        "linear": "blend",
        "linear_blend": "blend",
        "joukowsky": "joukowsky_limited",
        "limited_joukowsky": "joukowsky_limited",
        "water_column_rejoin": "joukowsky_limited",
    }
    model = aliases.get(raw_model, raw_model)
    if model not in {"blend", "joukowsky_limited"}:
        raise ValueError(
            "calculate_config.transient.cavitation.rejoin_model supports "
            "'blend' or 'joukowsky_limited'"
        )
    return {
        "model": model,
        "coefficient": max(
            _as_float(rejoin.get("coefficient", cavitation_cfg.get("rejoin_coefficient")), 0.5),
            0.0,
        ),
        "max_delta_head_m": max(
            _as_float(
                rejoin.get("max_delta_head_m", cavitation_cfg.get("max_rejoin_delta_head_m")),
                250.0,
            ),
            0.0,
        ),
        "time_weighted": _as_bool(
            rejoin.get("time_weighted", cavitation_cfg.get("rejoin_time_weighted")),
            True,
        ),
    }


def _empty_rejoin_fields(rejoin_cfg: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "rejoin_model": rejoin_cfg.get("model", "blend"),
        "rejoin_flow_convergence_m3s": 0.0,
        "rejoin_raw_delta_head_m": 0.0,
        "rejoin_applied_delta_head_m": 0.0,
        "rejoin_head_m": None,
        "rejoin_pressure_pa": None,
        "rejoin_limited": False,
    }


def _rejoin_head(
    vapor_head_m: float,
    regular_head_m: float,
    q_in_m3s: float,
    q_out_m3s: float,
    area_m2: float,
    wave_speed_mps: float,
    collapse_fraction: Optional[float],
    elevation_m: float,
    rejoin_cfg: Dict[str, Any],
) -> Tuple[float, Dict[str, Any]]:
    fraction = min(max(collapse_fraction if collapse_fraction is not None else 1.0, 0.0), 1.0)
    remaining_fraction = max(1.0 - fraction, 0.0)
    base_head = max(
        vapor_head_m,
        vapor_head_m + remaining_fraction * (regular_head_m - vapor_head_m),
    )
    fields = _empty_rejoin_fields(rejoin_cfg)
    fields["rejoin_head_m"] = base_head
    fields["rejoin_pressure_pa"] = _head_to_abs_pressure_pa(base_head, elevation_m)
    if rejoin_cfg.get("model") != "joukowsky_limited":
        return base_head, fields

    flow_convergence = max(q_in_m3s - q_out_m3s, 0.0)
    raw_delta = (
        rejoin_cfg["coefficient"]
        * max(wave_speed_mps, 0.0)
        * flow_convergence
        / (GRAVITY * max(area_m2, 1.0e-12))
    )
    candidate_delta = raw_delta * remaining_fraction if rejoin_cfg.get("time_weighted") else raw_delta
    max_delta = rejoin_cfg["max_delta_head_m"]
    applied_delta = min(candidate_delta, max_delta)
    head_m = base_head + applied_delta
    fields.update(
        {
            "rejoin_flow_convergence_m3s": flow_convergence,
            "rejoin_raw_delta_head_m": raw_delta,
            "rejoin_applied_delta_head_m": applied_delta,
            "rejoin_head_m": head_m,
            "rejoin_pressure_pa": _head_to_abs_pressure_pa(head_m, elevation_m),
            "rejoin_limited": candidate_delta > max_delta + 1.0e-12,
        }
    )
    return head_m, fields


def _junction_rejoin_scale(
    terms: List[Tuple[str, str, float, float]],
    runtime: Dict[str, LinkRuntime],
) -> Tuple[float, float]:
    total_area = 0.0
    weighted_wave_speed = 0.0
    for link_id, _endpoint, _characteristic, conductance in terms:
        rt = runtime[link_id]
        area = rt.link.area_m2 * max(conductance, 1.0e-4)
        total_area += area
        weighted_wave_speed += area * rt.effective_wave_speed_mps
    if total_area <= 0.0:
        return 1.0, 0.0
    return total_area, weighted_wave_speed / total_area


def _node_dvcm_head(
    node: Any,
    terms: List[Tuple[str, str, float, float]],
    runtime: Dict[str, LinkRuntime],
    regular_head_m: float,
    forced_leave_m3s: float,
    old_volume_m3: float,
    old_rate_m3s: float,
    was_active: bool,
    vapor_pressure_pa: float,
    volume_tolerance_m3: float,
    t_s: float,
    dt_s: float,
    rejoin_cfg: Dict[str, Any],
    cavitation_rows: List[Dict[str, Any]],
) -> Tuple[float, float, float, bool]:
    vapor_head = _vapor_head_m(vapor_pressure_pa, node.elevation_m)
    if not was_active and regular_head_m >= vapor_head:
        return regular_head_m, 0.0, 0.0, False
    integration_old_rate = old_rate_m3s if was_active else 0.0

    signed_leave_flows: List[float] = []
    seed_volume = 0.0
    for link_id, endpoint, characteristic, conductance in terms:
        rt = runtime[link_id]
        if endpoint == "start":
            q_link = conductance * (vapor_head - characteristic) / rt.b
            signed_leave_flows.append(q_link)
        else:
            q_link = conductance * (characteristic - vapor_head) / rt.b
            signed_leave_flows.append(-q_link)
        seed_volume += (
            0.5
            * rt.link.area_m2
            * rt.dx_m
            * GRAVITY
            * max(vapor_head - regular_head_m, 0.0)
            / max(rt.effective_wave_speed_mps * rt.effective_wave_speed_mps, 1.0e-12)
        )

    signed_leave_flows.extend([node.demand_m3s, forced_leave_m3s])
    new_rate = sum(signed_leave_flows)
    integrated_change = 0.5 * dt_s * (integration_old_rate + new_rate)
    candidate_volume = old_volume_m3 + integrated_change
    q_out = sum(max(value, 0.0) for value in signed_leave_flows)
    q_in = sum(max(-value, 0.0) for value in signed_leave_flows)
    phase = None
    collapse_fraction = None
    collapse_time_s = None
    continuity_residual = 0.0
    rejoin_fields = _empty_rejoin_fields(rejoin_cfg)

    if candidate_volume > volume_tolerance_m3 or (regular_head_m < vapor_head and not was_active):
        if was_active:
            new_volume = max(candidate_volume, volume_tolerance_m3)
        else:
            new_volume = max(candidate_volume, seed_volume, volume_tolerance_m3)
        volume_change = new_volume - old_volume_m3
        continuity_residual = 0.0 if not was_active else volume_change - integrated_change
        if not was_active:
            phase = "node_formed"
        elif volume_change > volume_tolerance_m3:
            phase = "node_growing"
        elif volume_change < -volume_tolerance_m3:
            phase = "node_shrinking"
        else:
            phase = "node_stable"
        head_m = vapor_head
        active = True
    else:
        collapse_fraction = _collapse_fraction(old_volume_m3, integration_old_rate, new_rate, dt_s)
        collapse_time_s = t_s - dt_s + collapse_fraction * dt_s
        area_m2, wave_speed_mps = _junction_rejoin_scale(terms, runtime)
        head_m, rejoin_fields = _rejoin_head(
            vapor_head_m=vapor_head,
            regular_head_m=regular_head_m,
            q_in_m3s=q_in,
            q_out_m3s=q_out,
            area_m2=area_m2,
            wave_speed_mps=wave_speed_mps,
            collapse_fraction=collapse_fraction,
            elevation_m=node.elevation_m,
            rejoin_cfg=rejoin_cfg,
        )
        new_volume = 0.0
        volume_change = -old_volume_m3
        phase = "node_collapsed"
        active = False

    cavitation_rows.append(
        {
            "time_s": t_s,
            "link_id": None,
            "node_id": node.id,
            "tp_id": node.tp_id,
            "point_index": node.id,
            "x_m": None,
            "location_type": "junction",
            "phase": phase,
            "elevation_m": node.elevation_m,
            "head_before_m": regular_head_m,
            "vapor_head_m": vapor_head,
            "head_deficit_m": max(vapor_head - regular_head_m, 0.0),
            "q_in_m3s": q_in,
            "q_out_m3s": q_out,
            "flow_imbalance_m3s": new_rate,
            "volume_change_m3": volume_change,
            "continuity_residual_m3": continuity_residual,
            "collapse_fraction": collapse_fraction,
            "collapse_time_s": collapse_time_s,
            "cavity_volume_m3": new_volume,
            "approx_cavity_volume_m3": new_volume,
            **rejoin_fields,
        }
    )
    if active:
        balance_rate = new_rate
    else:
        final_signed_leave = []
        for link_id, endpoint, characteristic, conductance in terms:
            rt = runtime[link_id]
            if endpoint == "start":
                final_signed_leave.append(conductance * (head_m - characteristic) / rt.b)
            else:
                final_signed_leave.append(-conductance * (characteristic - head_m) / rt.b)
        final_signed_leave.extend([node.demand_m3s, forced_leave_m3s])
        balance_rate = sum(final_signed_leave)
    return head_m, new_volume, balance_rate, active


def _enforce_cavitation(
    network: TransientNetwork,
    runtime: Dict[str, LinkRuntime],
    old_h: Dict[str, List[float]],
    old_q_left: Dict[str, List[float]],
    old_q_right: Dict[str, List[float]],
    new_h: Dict[str, List[float]],
    new_q: Dict[str, List[float]],
    t_s: float,
    dt_s: float,
    vapor_pressure_pa: float,
    cavitation_model: str,
    cavity_volume_tolerance_m3: float,
    rejoin_cfg: Dict[str, Any],
    endpoint_dvcm_boundaries: Dict[Tuple[str, int], Dict[str, Any]],
    cavitation_rows: List[Dict[str, Any]],
) -> None:
    if cavitation_model in {"", "none", "off", "disabled"}:
        for link_id, rt in runtime.items():
            rt.q_left = list(new_q[link_id])
            rt.q_right = list(new_q[link_id])
            rt.cavity_volume_m3 = [0.0 for _ in rt.cavity_volume_m3]
            rt.cavity_active = [False for _ in rt.cavity_active]
        return
    if cavitation_model not in {"pressure_clamp", "dvc_approx", "dvcm_approx", "dvcm"}:
        raise ValueError("calculate_config.transient.cavitation.model supports 'pressure_clamp', 'dvcm' or 'none'")
    for link_id, rt in runtime.items():
        link = rt.link
        start_node = network.nodes[link.start_node]
        end_node = network.nodes[link.end_node]
        next_q_left = list(new_q[link_id])
        next_q_right = list(new_q[link_id])
        next_volumes = [0.0 for _ in rt.cavity_volume_m3]
        next_active = [False for _ in rt.cavity_active]
        for idx, head in enumerate(list(new_h[link_id])):
            ratio = idx / max(rt.segment_count, 1)
            elevation = start_node.elevation_m + (end_node.elevation_m - start_node.elevation_m) * ratio
            vapor_head = _vapor_head_m(vapor_pressure_pa, elevation)
            control_length = rt.dx_m
            if idx == 0 or idx == rt.segment_count:
                control_length *= 0.5
            old_volume = rt.cavity_volume_m3[idx]
            was_active = rt.cavity_active[idx]
            location_type = "interior" if 0 < idx < rt.segment_count else "endpoint"
            phase = None
            q_in = new_q[link_id][idx]
            q_out = new_q[link_id][idx]
            volume_change = 0.0
            continuity_residual = 0.0
            collapse_fraction = None
            collapse_time_s = None
            head_before = head
            rejoin_fields = _empty_rejoin_fields(rejoin_cfg)

            if cavitation_model == "dvcm" and location_type == "interior":
                q_upstream = old_q_right[link_id][idx - 1]
                q_downstream = old_q_left[link_id][idx + 1]
                cp = old_h[link_id][idx - 1] + rt.b * q_upstream - rt.r * q_upstream * abs(q_upstream)
                cm = old_h[link_id][idx + 1] - rt.b * q_downstream + rt.r * q_downstream * abs(q_downstream)
                regular_head = 0.5 * (cp + cm)
                regular_flow = (cp - cm) / (2.0 * rt.b)
                if was_active or regular_head < vapor_head:
                    q_in = (cp - vapor_head) / rt.b
                    q_out = (vapor_head - cm) / rt.b
                    old_rate = old_q_right[link_id][idx] - old_q_left[link_id][idx] if was_active else 0.0
                    new_rate = q_out - q_in
                    integrated_change = 0.5 * dt_s * (old_rate + new_rate)
                    candidate_volume = old_volume + integrated_change
                    seed_volume = (
                        link.area_m2
                        * control_length
                        * GRAVITY
                        * max(vapor_head - regular_head, 0.0)
                        / max(rt.effective_wave_speed_mps * rt.effective_wave_speed_mps, 1.0e-12)
                    )
                    if candidate_volume > cavity_volume_tolerance_m3 or (
                        regular_head < vapor_head and not was_active
                    ):
                        if was_active:
                            new_volume = max(candidate_volume, cavity_volume_tolerance_m3)
                        else:
                            new_volume = max(candidate_volume, seed_volume, cavity_volume_tolerance_m3)
                        volume_change = new_volume - old_volume
                        continuity_residual = 0.0 if not was_active else volume_change - integrated_change
                        new_h[link_id][idx] = vapor_head
                        new_q[link_id][idx] = 0.5 * (q_in + q_out)
                        next_q_left[idx] = q_in
                        next_q_right[idx] = q_out
                        next_volumes[idx] = new_volume
                        next_active[idx] = True
                        if not was_active:
                            phase = "formed"
                        elif volume_change > cavity_volume_tolerance_m3:
                            phase = "growing"
                        elif volume_change < -cavity_volume_tolerance_m3:
                            phase = "shrinking"
                        else:
                            phase = "stable"
                    else:
                        collapse_fraction = _collapse_fraction(
                            old_volume,
                            old_rate,
                            new_rate,
                            dt_s,
                        )
                        collapse_time_s = t_s - dt_s + collapse_fraction * dt_s
                        remaining_fraction = max(1.0 - collapse_fraction, 0.0)
                        cavity_flow = 0.5 * (q_in + q_out)
                        rejoined_head, rejoin_fields = _rejoin_head(
                            vapor_head_m=vapor_head,
                            regular_head_m=regular_head,
                            q_in_m3s=q_in,
                            q_out_m3s=q_out,
                            area_m2=link.area_m2,
                            wave_speed_mps=rt.effective_wave_speed_mps,
                            collapse_fraction=collapse_fraction,
                            elevation_m=elevation,
                            rejoin_cfg=rejoin_cfg,
                        )
                        rejoined_flow = cavity_flow + remaining_fraction * (regular_flow - cavity_flow)
                        new_h[link_id][idx] = rejoined_head
                        new_q[link_id][idx] = rejoined_flow
                        next_q_left[idx] = rejoined_flow
                        next_q_right[idx] = rejoined_flow
                        volume_change = -old_volume
                        continuity_residual = 0.0
                        phase = "collapsed"
                else:
                    new_h[link_id][idx] = regular_head
                    new_q[link_id][idx] = regular_flow
                    next_q_left[idx] = regular_flow
                    next_q_right[idx] = regular_flow
                head = new_h[link_id][idx]
            elif (
                cavitation_model == "dvcm"
                and location_type == "endpoint"
                and (link_id, idx) in endpoint_dvcm_boundaries
            ):
                boundary = endpoint_dvcm_boundaries[(link_id, idx)]
                endpoint = str(boundary["endpoint"])
                external_flow = _as_float(boundary.get("external_flow_m3s"), new_q[link_id][idx])
                regular_head = head
                regular_flow = external_flow
                if endpoint == "start":
                    q_int = old_q_left[link_id][1] if rt.segment_count >= 1 else old_q_left[link_id][0]
                    h_int = old_h[link_id][1] if rt.segment_count >= 1 else old_h[link_id][0]
                    characteristic = h_int - rt.b * q_int + rt.r * q_int * abs(q_int)
                    pipe_flow = (vapor_head - characteristic) / rt.b
                    q_in = external_flow
                    q_out = pipe_flow
                else:
                    q_int = old_q_right[link_id][-2] if rt.segment_count >= 1 else old_q_right[link_id][-1]
                    h_int = old_h[link_id][-2] if rt.segment_count >= 1 else old_h[link_id][-1]
                    characteristic = h_int + rt.b * q_int - rt.r * q_int * abs(q_int)
                    pipe_flow = (characteristic - vapor_head) / rt.b
                    q_in = pipe_flow
                    q_out = external_flow
                if was_active or regular_head < vapor_head:
                    old_rate = old_q_right[link_id][idx] - old_q_left[link_id][idx] if was_active else 0.0
                    new_rate = q_out - q_in
                    integrated_change = 0.5 * dt_s * (old_rate + new_rate)
                    candidate_volume = old_volume + integrated_change
                    seed_volume = (
                        link.area_m2
                        * control_length
                        * GRAVITY
                        * max(vapor_head - regular_head, 0.0)
                        / max(rt.effective_wave_speed_mps * rt.effective_wave_speed_mps, 1.0e-12)
                    )
                    if candidate_volume > cavity_volume_tolerance_m3 or (
                        regular_head < vapor_head and not was_active
                    ):
                        if was_active:
                            new_volume = max(candidate_volume, cavity_volume_tolerance_m3)
                        else:
                            new_volume = max(candidate_volume, seed_volume, cavity_volume_tolerance_m3)
                        volume_change = new_volume - old_volume
                        continuity_residual = 0.0 if not was_active else volume_change - integrated_change
                        new_h[link_id][idx] = vapor_head
                        new_q[link_id][idx] = 0.5 * (q_in + q_out)
                        next_q_left[idx] = q_in
                        next_q_right[idx] = q_out
                        next_volumes[idx] = new_volume
                        next_active[idx] = True
                        if not was_active:
                            phase = "endpoint_formed"
                        elif volume_change > cavity_volume_tolerance_m3:
                            phase = "endpoint_growing"
                        elif volume_change < -cavity_volume_tolerance_m3:
                            phase = "endpoint_shrinking"
                        else:
                            phase = "endpoint_stable"
                    else:
                        collapse_fraction = _collapse_fraction(old_volume, old_rate, new_rate, dt_s)
                        collapse_time_s = t_s - dt_s + collapse_fraction * dt_s
                        remaining_fraction = max(1.0 - collapse_fraction, 0.0)
                        rejoined_head, rejoin_fields = _rejoin_head(
                            vapor_head_m=vapor_head,
                            regular_head_m=regular_head,
                            q_in_m3s=q_in,
                            q_out_m3s=q_out,
                            area_m2=link.area_m2,
                            wave_speed_mps=rt.effective_wave_speed_mps,
                            collapse_fraction=collapse_fraction,
                            elevation_m=elevation,
                            rejoin_cfg=rejoin_cfg,
                        )
                        new_h[link_id][idx] = rejoined_head
                        new_q[link_id][idx] = regular_flow
                        next_q_left[idx] = regular_flow
                        next_q_right[idx] = regular_flow
                        volume_change = -old_volume
                        phase = "endpoint_collapsed"
                else:
                    new_q[link_id][idx] = regular_flow
                    next_q_left[idx] = regular_flow
                    next_q_right[idx] = regular_flow
                head = new_h[link_id][idx]
            elif head < vapor_head:
                deficit_head = vapor_head - head
                approx_volume = (
                    link.area_m2
                    * control_length
                    * GRAVITY
                    * deficit_head
                    / max(rt.effective_wave_speed_mps * rt.effective_wave_speed_mps, 1.0e-12)
                )
                new_h[link_id][idx] = vapor_head
                next_volumes[idx] = approx_volume
                next_active[idx] = True
                volume_change = approx_volume - old_volume
                phase = "endpoint_clamp" if location_type == "endpoint" and cavitation_model == "dvcm" else "clamped"

            if phase is None:
                continue
            current_volume = next_volumes[idx]
            cavitation_rows.append(
                {
                    "time_s": t_s,
                    "link_id": link_id,
                    "tp_id": link.tp_id,
                    "point_index": idx,
                    "x_m": rt.dx_m * idx,
                    "location_type": location_type,
                    "phase": phase,
                    "elevation_m": elevation,
                    "head_before_m": head_before,
                    "vapor_head_m": vapor_head,
                    "head_deficit_m": max(vapor_head - head_before, 0.0),
                    "q_in_m3s": q_in,
                    "q_out_m3s": q_out,
                    "flow_imbalance_m3s": q_out - q_in,
                    "volume_change_m3": volume_change,
                    "continuity_residual_m3": continuity_residual,
                    "collapse_fraction": collapse_fraction,
                    "collapse_time_s": collapse_time_s,
                    "cavity_volume_m3": current_volume,
                    "approx_cavity_volume_m3": current_volume,
                    **rejoin_fields,
                }
            )
        rt.q_left = next_q_left
        rt.q_right = next_q_right
        rt.cavity_volume_m3 = next_volumes
        rt.cavity_active = next_active


def _cavitation_summary(
    rows: List[Dict[str, Any]],
    dt_s: float,
    model: str,
    rejoin_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    rejoin_model = (rejoin_cfg or {}).get("model", "blend")
    if not rows:
        return {
            "enabled": model not in {"", "none", "off", "disabled"},
            "model": model,
            "rejoin_model": rejoin_model,
            "row_count": 0,
            "location_count": 0,
            "max_head_deficit_m": 0.0,
            "max_cavity_volume_m3": 0.0,
            "total_cavity_volume_time_m3s": 0.0,
            "formed_count": 0,
            "collapse_count": 0,
            "endpoint_formed_count": 0,
            "endpoint_collapse_count": 0,
            "node_formed_count": 0,
            "node_collapse_count": 0,
            "max_active_cavity_count": 0,
            "rejoin_event_count": 0,
            "rejoin_impulse_count": 0,
            "limited_rejoin_count": 0,
            "max_rejoin_delta_head_m": 0.0,
            "max_rejoin_raw_delta_head_m": 0.0,
            "max_rejoin_pressure_pa": 0.0,
        }
    locations = {
        (
            row.get("node_id") or row.get("link_id"),
            row.get("point_index"),
        )
        for row in rows
    }
    active_by_time: Dict[float, int] = {}
    for row in rows:
        if row.get("phase") not in {"collapsed", "endpoint_collapsed", "node_collapsed"} and _as_float(row.get("cavity_volume_m3"), 0.0) > 0.0:
            time_s = _as_float(row.get("time_s"), 0.0)
            active_by_time[time_s] = active_by_time.get(time_s, 0) + 1
    return {
        "enabled": model not in {"", "none", "off", "disabled"},
        "model": model,
        "rejoin_model": rejoin_model,
        "row_count": len(rows),
        "location_count": len(locations),
        "max_head_deficit_m": max(_as_float(row.get("head_deficit_m"), 0.0) for row in rows),
        "max_cavity_volume_m3": max(_as_float(row.get("cavity_volume_m3", row.get("approx_cavity_volume_m3")), 0.0) for row in rows),
        "total_cavity_volume_time_m3s": sum(_as_float(row.get("cavity_volume_m3", row.get("approx_cavity_volume_m3")), 0.0) * dt_s for row in rows),
        "formed_count": sum(
            1 for row in rows if row.get("phase") in {"formed", "endpoint_formed", "node_formed"}
        ),
        "collapse_count": sum(
            1 for row in rows if row.get("phase") in {"collapsed", "endpoint_collapsed", "node_collapsed"}
        ),
        "endpoint_formed_count": sum(1 for row in rows if row.get("phase") == "endpoint_formed"),
        "endpoint_collapse_count": sum(1 for row in rows if row.get("phase") == "endpoint_collapsed"),
        "node_formed_count": sum(1 for row in rows if row.get("phase") == "node_formed"),
        "node_collapse_count": sum(1 for row in rows if row.get("phase") == "node_collapsed"),
        "max_active_cavity_count": max(active_by_time.values(), default=0),
        "rejoin_event_count": sum(
            1 for row in rows if row.get("phase") in {"collapsed", "endpoint_collapsed", "node_collapsed"}
        ),
        "rejoin_impulse_count": sum(
            1 for row in rows if _as_float(row.get("rejoin_applied_delta_head_m"), 0.0) > 0.0
        ),
        "limited_rejoin_count": sum(1 for row in rows if row.get("rejoin_limited") is True),
        "max_rejoin_delta_head_m": max(_as_float(row.get("rejoin_applied_delta_head_m"), 0.0) for row in rows),
        "max_rejoin_raw_delta_head_m": max(_as_float(row.get("rejoin_raw_delta_head_m"), 0.0) for row in rows),
        "max_rejoin_pressure_pa": max(_as_float(row.get("rejoin_pressure_pa"), 0.0) for row in rows),
    }


def _total_cavity_volume(
    runtime: Dict[str, LinkRuntime],
    node_cavity_volume_m3: Optional[Dict[str, float]] = None,
) -> float:
    return sum(sum(rt.cavity_volume_m3) for rt in runtime.values()) + sum(
        (node_cavity_volume_m3 or {}).values()
    )


def _elastic_storage_change_m3(
    runtime: Dict[str, LinkRuntime],
    old_h: Dict[str, List[float]],
) -> float:
    change = 0.0
    for link_id, rt in runtime.items():
        coefficient = (
            rt.link.area_m2
            * rt.dx_m
            * GRAVITY
            / max(rt.effective_wave_speed_mps * rt.effective_wave_speed_mps, 1.0e-12)
        )
        for idx, head in enumerate(rt.h):
            weight = 0.5 if idx in {0, rt.segment_count} else 1.0
            change += weight * coefficient * (head - old_h[link_id][idx])
    return change


def _node_leave_flow_m3s(
    runtime: Dict[str, LinkRuntime],
    endpoints: List[Tuple[str, str]],
) -> float:
    total = 0.0
    for link_id, endpoint in endpoints:
        rt = runtime[link_id]
        if endpoint == "start":
            total += rt.q_right[0]
        else:
            total -= rt.q_left[-1]
    return total


def _protection_flow_for_mass_balance(
    spec: ProtectionDeviceSpec,
    state: Any,
    node: Any,
    head_m: float,
    t_s: float,
    activation_overrides: Dict[str, Dict[str, Any]],
) -> float:
    override = activation_overrides.get(spec.device_id)
    if override is not None:
        return _as_float(override.get("flow_leave_m3s"), 0.0)
    flow, _active, _metrics = protection_flow_leave_m3s(spec, state, node, head_m, t_s)
    return flow


def _mass_balance_row(
    network: TransientNetwork,
    runtime: Dict[str, LinkRuntime],
    adjacency: Dict[str, List[Tuple[str, str]]],
    old_h: Dict[str, List[float]],
    old_cavity_volume_m3: float,
    node_cavity_volume_m3: Dict[str, float],
    node_cavity_rate_m3s: Dict[str, float],
    protection_by_node: Dict[str, List[ProtectionDeviceSpec]],
    protection_states: Dict[str, Any],
    protection_activations: Dict[str, Dict[str, Any]],
    forced: Dict[Tuple[str, str], Dict[str, Any]],
    t_s: float,
    dt_s: float,
    cavitation_rows: List[Dict[str, Any]],
    previous_row: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    fixed_boundary_inflow = 0.0
    protection_outflow = 0.0
    demand_outflow = sum(max(node.demand_m3s, 0.0) for node in network.nodes.values())
    max_junction_residual = 0.0
    sum_sq_junction_residual = 0.0
    junction_count = 0
    node_heads: Dict[str, float] = {}
    forced_boundary_nodes = set()
    for link_id, endpoint in forced:
        rt = runtime[link_id]
        node_id = rt.link.start_node if endpoint == "start" else rt.link.end_node
        if len(adjacency.get(node_id, [])) == 1:
            forced_boundary_nodes.add(node_id)

    for node_id, endpoints in adjacency.items():
        node = network.nodes[node_id]
        samples = []
        for link_id, endpoint in endpoints:
            rt = runtime[link_id]
            samples.append(rt.h[0] if endpoint == "start" else rt.h[-1])
        head = sum(samples) / len(samples) if samples else (node.fixed_head_m or node.elevation_m)
        node_heads[node_id] = head
        node_protection = 0.0
        for spec in protection_by_node.get(node_id, []):
            node_protection += _protection_flow_for_mass_balance(
                spec,
                protection_states[spec.device_id],
                node,
                head,
                t_s,
                protection_activations,
            )
        protection_outflow += node_protection
        leave_flow = _node_leave_flow_m3s(runtime, endpoints)
        if node.fixed_head_m is not None:
            fixed_boundary_inflow += leave_flow + node.demand_m3s + node_protection
        elif node_id in forced_boundary_nodes:
            continue
        else:
            residual = (
                leave_flow
                + node.demand_m3s
                + node_protection
                - _as_float(node_cavity_rate_m3s.get(node_id), 0.0)
            )
            max_junction_residual = max(max_junction_residual, abs(residual))
            sum_sq_junction_residual += residual * residual
            junction_count += 1

    forced_boundary_inflow = 0.0
    for (link_id, endpoint), values in forced.items():
        rt = runtime[link_id]
        node_id = rt.link.start_node if endpoint == "start" else rt.link.end_node
        if network.nodes[node_id].fixed_head_m is not None or len(adjacency.get(node_id, [])) != 1:
            continue
        q = _as_float(values.get("flow_m3s"), 0.0)
        forced_boundary_inflow += q if endpoint == "start" else -q

    elastic_change = _elastic_storage_change_m3(runtime, old_h)
    cavity_volume = _total_cavity_volume(runtime, node_cavity_volume_m3)
    cavity_change = cavity_volume - old_cavity_volume_m3
    external_inflow = fixed_boundary_inflow + forced_boundary_inflow
    current_net_rate = external_inflow - demand_outflow - protection_outflow
    previous_net_rate = current_net_rate
    if previous_row is not None:
        previous_net_rate = (
            _as_float(previous_row.get("boundary_inflow_m3s"))
            - _as_float(previous_row.get("demand_outflow_m3s"))
            - _as_float(previous_row.get("protection_outflow_m3s"))
        )
    net_flow_volume = 0.5 * (previous_net_rate + current_net_rate) * dt_s
    stored_water_change = elastic_change - cavity_change
    residual_volume = net_flow_volume - stored_water_change
    denominator = max(
        abs(external_inflow * dt_s)
        + abs(demand_outflow * dt_s)
        + abs(protection_outflow * dt_s)
        + abs(stored_water_change),
        1.0e-12,
    )
    current_cavity_rows = [row for row in cavitation_rows if abs(_as_float(row.get("time_s")) - t_s) <= 1.0e-9]
    cavity_continuity_residual = sum(
        abs(_as_float(row.get("continuity_residual_m3"), 0.0)) for row in current_cavity_rows
    )
    return {
        "time_s": t_s,
        "boundary_inflow_m3s": external_inflow,
        "demand_outflow_m3s": demand_outflow,
        "protection_outflow_m3s": protection_outflow,
        "elastic_storage_change_m3": elastic_change,
        "cavity_volume_change_m3": cavity_change,
        "total_cavity_volume_m3": cavity_volume,
        "net_flow_volume_m3": net_flow_volume,
        "stored_water_change_m3": stored_water_change,
        "global_residual_m3": residual_volume,
        "global_relative_error_pct": abs(residual_volume) / denominator * 100.0,
        "max_junction_residual_m3s": max_junction_residual,
        "rms_junction_residual_m3s": math.sqrt(sum_sq_junction_residual / max(junction_count, 1)),
        "cavity_continuity_residual_m3": cavity_continuity_residual,
    }


def _mass_balance_summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not rows:
        return {
            "row_count": 0,
            "max_global_residual_m3": 0.0,
            "cumulative_absolute_global_residual_m3": 0.0,
            "max_global_relative_error_pct": 0.0,
            "max_junction_residual_m3s": 0.0,
            "max_cavity_continuity_residual_m3": 0.0,
        }
    return {
        "row_count": len(rows),
        "max_global_residual_m3": max(abs(_as_float(row.get("global_residual_m3"))) for row in rows),
        "cumulative_absolute_global_residual_m3": sum(abs(_as_float(row.get("global_residual_m3"))) for row in rows),
        "max_global_relative_error_pct": max(_as_float(row.get("global_relative_error_pct")) for row in rows),
        "max_junction_residual_m3s": max(_as_float(row.get("max_junction_residual_m3s")) for row in rows),
        "max_cavity_continuity_residual_m3": max(
            _as_float(row.get("cavity_continuity_residual_m3")) for row in rows
        ),
    }


def _raw_protection_devices(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = cfg.get("protection_devices", cfg.get("protective_devices"))
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    protection = cfg.get("protection")
    if isinstance(protection, dict) and isinstance(protection.get("devices"), list):
        return [item for item in protection["devices"] if isinstance(item, dict)]
    return []


def _node_initial_head(network: TransientNetwork, runtime: Dict[str, LinkRuntime], node_id: str) -> float:
    samples: List[float] = []
    for rt in runtime.values():
        if rt.link.start_node == node_id:
            samples.append(rt.h[0])
        if rt.link.end_node == node_id:
            samples.append(rt.h[-1])
    if samples:
        return sum(samples) / len(samples)
    return network.nodes[node_id].fixed_head_m or network.nodes[node_id].elevation_m


def _solve_node_head_with_protection(
    terms: List[Tuple[str, str, float, float]],
    runtime: Dict[str, LinkRuntime],
    node: Any,
    forced_leave: float,
    protection_specs: List[ProtectionDeviceSpec],
    protection_states: Dict[str, Any],
    t_s: float,
) -> float:
    numerator = sum(conductance * c / runtime[link_id].b for link_id, _e, c, conductance in terms)
    denominator = sum(conductance / runtime[link_id].b for link_id, _e, _c, conductance in terms)
    linear_head = (numerator - node.demand_m3s - forced_leave) / max(denominator, 1.0e-12)
    if not protection_specs:
        return linear_head

    def residual(head_m: float) -> float:
        link_leave = sum(
            conductance * (head_m - characteristic) / runtime[link_id].b
            for link_id, _endpoint, characteristic, conductance in terms
        )
        protection_leave = 0.0
        for spec in protection_specs:
            q_leave, _active, _metrics = protection_flow_leave_m3s(
                spec, protection_states[spec.device_id], node, head_m, t_s
            )
            protection_leave += q_leave
        return link_leave + node.demand_m3s + forced_leave + protection_leave

    heads = [linear_head] + [item[2] for item in terms]
    low = min(heads) - 200.0
    high = max(heads) + 200.0
    f_low = residual(low)
    f_high = residual(high)
    for _ in range(20):
        if f_low <= 0.0 <= f_high:
            break
        span = high - low
        if f_low > 0.0:
            high = low
            low -= max(span, 100.0)
            f_high = f_low
            f_low = residual(low)
        elif f_high < 0.0:
            low = high
            high += max(span, 100.0)
            f_low = f_high
            f_high = residual(high)
    if not (f_low <= 0.0 <= f_high):
        return linear_head
    for _ in range(50):
        mid = 0.5 * (low + high)
        f_mid = residual(mid)
        if abs(f_mid) <= 1.0e-10 or abs(high - low) <= 1.0e-9:
            return mid
        if f_mid < 0.0:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high)


def _endpoint_characteristic(
    rt: LinkRuntime,
    old_h: Dict[str, List[float]],
    old_q_left: Dict[str, List[float]],
    old_q_right: Dict[str, List[float]],
    link_id: str,
    endpoint: str,
) -> float:
    if endpoint == "start":
        q_int = old_q_left[link_id][1] if rt.segment_count >= 1 else old_q_left[link_id][0]
        h_int = old_h[link_id][1] if rt.segment_count >= 1 else old_h[link_id][0]
        return h_int - rt.b * q_int + rt.r * q_int * abs(q_int)
    q_int = old_q_right[link_id][-2] if rt.segment_count >= 1 else old_q_right[link_id][-1]
    h_int = old_h[link_id][-2] if rt.segment_count >= 1 else old_h[link_id][-1]
    return h_int + rt.b * q_int - rt.r * q_int * abs(q_int)


def _set_endpoint_head(
    rt: LinkRuntime,
    new_h: Dict[str, List[float]],
    new_q: Dict[str, List[float]],
    old_h: Dict[str, List[float]],
    old_q_left: Dict[str, List[float]],
    old_q_right: Dict[str, List[float]],
    link_id: str,
    endpoint: str,
    head_m: float,
) -> None:
    characteristic = _endpoint_characteristic(rt, old_h, old_q_left, old_q_right, link_id, endpoint)
    if endpoint == "start":
        new_h[link_id][0] = head_m
        new_q[link_id][0] = (head_m - characteristic) / rt.b
    else:
        new_h[link_id][-1] = head_m
        new_q[link_id][-1] = (characteristic - head_m) / rt.b


def _apply_protection_head_limits(
    network: TransientNetwork,
    runtime: Dict[str, LinkRuntime],
    adjacency: Dict[str, List[Tuple[str, str]]],
    new_h: Dict[str, List[float]],
    new_q: Dict[str, List[float]],
    old_h: Dict[str, List[float]],
    old_q_left: Dict[str, List[float]],
    old_q_right: Dict[str, List[float]],
    protection_by_node: Dict[str, List[ProtectionDeviceSpec]],
    protection_states: Dict[str, Any],
    t_s: float,
) -> Dict[str, Dict[str, Any]]:
    activations: Dict[str, Dict[str, Any]] = {}
    for node_id, specs in protection_by_node.items():
        endpoints = adjacency.get(node_id, [])
        if not endpoints:
            continue
        samples = []
        for link_id, endpoint in endpoints:
            samples.append(new_h[link_id][0] if endpoint == "start" else new_h[link_id][-1])
        if not samples:
            continue
        head = sum(samples) / len(samples)
        min_head: Optional[float] = None
        max_head: Optional[float] = None
        node = network.nodes[node_id]
        for spec in specs:
            lower, upper = head_limit_for_device(spec, node)
            if lower is not None:
                min_head = lower if min_head is None else max(min_head, lower)
            if upper is not None:
                max_head = upper if max_head is None else min(max_head, upper)
        limited_head = head
        if min_head is not None and limited_head < min_head:
            limited_head = min_head
        if max_head is not None and limited_head > max_head:
            limited_head = max_head
        if abs(limited_head - head) <= 1.0e-12:
            continue
        for spec in specs:
            q_leave, active, metrics = protection_flow_leave_m3s(
                spec,
                protection_states[spec.device_id],
                node,
                head,
                t_s,
            )
            if active:
                metrics = dict(metrics)
                metrics["raw_node_head_m"] = head
                metrics["limited_node_head_m"] = limited_head
                metrics["head_control_active"] = True
                activations[spec.device_id] = {"flow_leave_m3s": q_leave, "active": active, "metrics": metrics}
        for link_id, endpoint in endpoints:
            _set_endpoint_head(
                runtime[link_id],
                new_h,
                new_q,
                old_h,
                old_q_left,
                old_q_right,
                link_id,
                endpoint,
                limited_head,
            )
    return activations


def _record_protection_rows(
    network: TransientNetwork,
    runtime: Dict[str, LinkRuntime],
    adjacency: Dict[str, List[Tuple[str, str]]],
    protection_specs: List[ProtectionDeviceSpec],
    protection_states: Dict[str, Any],
    t_s: float,
    dt_s: float,
    rows: List[Dict[str, Any]],
    update_state: bool,
    activation_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> None:
    activation_overrides = activation_overrides or {}
    for spec in protection_specs:
        node = network.nodes[spec.node_id]
        samples = []
        for link_id, endpoint in adjacency.get(spec.node_id, []):
            rt = runtime[link_id]
            samples.append(rt.h[0] if endpoint == "start" else rt.h[-1])
        head = sum(samples) / len(samples) if samples else (node.fixed_head_m or node.elevation_m)
        state = protection_states[spec.device_id]
        q_leave, active, metrics = protection_flow_leave_m3s(spec, state, node, head, t_s)
        override = activation_overrides.get(spec.device_id)
        if override is not None:
            q_leave = _as_float(override.get("flow_leave_m3s"), q_leave)
            active = bool(override.get("active", active))
            override_metrics = override.get("metrics")
            if isinstance(override_metrics, dict):
                metrics = {**metrics, **override_metrics}
        rows.append(protection_row(spec, state, node, t_s, head, q_leave, active, metrics))
        if update_state:
            update_protection_state(spec, state, node, q_leave, dt_s)


def _record_device_rows(
    network: TransientNetwork,
    runtime: Dict[str, LinkRuntime],
    device_specs: List[Any],
    t_s: float,
    rows: List[Dict[str, Any]],
    check_valve_state: Optional[Dict[str, bool]] = None,
    pump_speed_state: Optional[Dict[str, float]] = None,
) -> None:
    check_valve_state = check_valve_state or {}
    pump_speed_state = pump_speed_state or {}
    for spec in device_specs:
        rt = runtime.get(spec.link_id)
        if rt is None:
            continue
        link = rt.link
        pressure_start = _head_to_abs_pressure_pa(rt.h[0], network.nodes[link.start_node].elevation_m)
        pressure_end = _head_to_abs_pressure_pa(rt.h[-1], network.nodes[link.end_node].elevation_m)
        endpoint_flow = rt.q[0] if spec.boundary == "start" else rt.q[-1]
        rows.append(
            device_row(
                spec=spec,
                link=link,
                t_s=t_s,
                flow_m3s=endpoint_flow,
                head_start_m=rt.h[0],
                head_end_m=rt.h[-1],
                pressure_start_pa=pressure_start,
                pressure_end_pa=pressure_end,
                check_valve_is_closed=check_valve_state.get(spec.device_id, False),
                speed_ratio_override=pump_speed_state.get(spec.device_id),
            )
        )


def solve_transient(
    network: TransientNetwork,
    transient_cfg: Optional[Dict[str, Any]],
    output_dir: Path,
) -> Dict[str, Any]:
    cfg = transient_cfg or {}
    if not network.links:
        raise ValueError("transient network has no links")
    friction_model = str(cfg.get("friction_model", "steady")).strip().lower()
    if friction_model not in {"", "steady"}:
        raise ValueError("calculate_config.transient.friction_model currently supports only 'steady'")
    duration_s = _as_float(cfg.get("duration_s"), 60.0)
    if duration_s <= 0.0:
        raise ValueError("calculate_config.transient.duration_s must be > 0")
    dt_s = _auto_dt(network, cfg)
    step_count = int(math.ceil(duration_s / dt_s))
    max_steps = _as_int(cfg.get("max_steps"), 20000)
    if step_count > max_steps:
        raise ValueError(f"transient step count {step_count} exceeds max_steps {max_steps}")
    max_segments = _as_int(cfg.get("max_segments_per_link"), 200)
    runtime = _build_runtime(network, dt_s, max_segments)

    events = _parse_events(cfg.get("events", []))
    device_specs = build_device_specs(network, events, _match_link_ids, _event_boundary)
    protection_specs = build_protection_specs(network, _raw_protection_devices(cfg))
    protection_by_node: Dict[str, List[ProtectionDeviceSpec]] = {}
    for spec in protection_specs:
        protection_by_node.setdefault(spec.node_id, []).append(spec)
    link_device_specs: Dict[str, List[Any]] = {}
    endpoint_device_specs: Dict[Tuple[str, str], List[Any]] = {}
    for spec in device_specs:
        if spec.kind == "valve":
            valve_model = str(spec.event.metadata.get("valve_model", "terminal_loss")).strip().lower()
            if valve_model in {"inline", "inline_conductance"}:
                link_device_specs.setdefault(spec.link_id, []).append(spec)
            else:
                endpoint_device_specs.setdefault((spec.link_id, spec.boundary), []).append(spec)
        elif spec.kind == "pump":
            endpoint_device_specs.setdefault((spec.link_id, spec.boundary), []).append(spec)
    output_cfg = cfg.get("output", {}) if isinstance(cfg.get("output"), dict) else {}
    monitor_nodes, monitor_links = _monitor_ids(output_cfg, network, events)
    for spec in protection_specs:
        if spec.node_id not in monitor_nodes:
            monitor_nodes.append(spec.node_id)
    profile_links = [
        str(item)
        for item in (output_cfg.get("profile_links") or monitor_links)
        if str(item) in network.links
    ][:20]
    profile_interval_s = max(_as_float(output_cfg.get("profile_interval_s"), duration_s), dt_s)
    series_interval_s = max(_as_float(output_cfg.get("timeseries_interval_s"), dt_s), dt_s)
    vapor_pressure_pa = _as_float(cfg.get("vapor_pressure_pa"), DEFAULT_VAPOR_PRESSURE_PA)
    cavitation_cfg = cfg.get("cavitation", {}) if isinstance(cfg.get("cavitation"), dict) else {}
    cavitation_model = str(cavitation_cfg.get("model", "pressure_clamp")).strip().lower()
    vapor_pressure_pa = _as_float(cavitation_cfg.get("vapor_pressure_pa"), vapor_pressure_pa)
    cavity_volume_tolerance_m3 = max(_as_float(cavitation_cfg.get("volume_tolerance_m3"), 1.0e-10), 0.0)
    rejoin_cfg = _rejoin_config(cavitation_cfg)

    node_env, link_env = _initial_envelopes(network, runtime)
    node_rows: List[Dict[str, Any]] = []
    link_rows: List[Dict[str, Any]] = []
    profile_rows: List[Dict[str, Any]] = []
    device_rows: List[Dict[str, Any]] = []
    protection_rows: List[Dict[str, Any]] = []
    cavitation_rows: List[Dict[str, Any]] = []
    mass_balance_rows: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    pump_speed_state: Dict[str, float] = {}
    protection_states = initial_protection_states(
        protection_specs,
        network,
        lambda node_id: _node_initial_head(network, runtime, node_id),
    )
    for spec in device_specs:
        if spec.kind == "pump":
            raw_curve = spec.event.metadata.get("speed_curve")
            if isinstance(raw_curve, dict):
                pump_speed_state[spec.device_id] = _as_float(
                    raw_curve.get("initial_speed_ratio"),
                    0.0 if spec.event.type == "pump_start" else 1.0,
                )
    _record_timeseries(network, runtime, 0.0, monitor_nodes, monitor_links, node_rows, link_rows)
    if profile_links:
        _record_profiles(network, runtime, 0.0, profile_links, profile_rows)
    _record_device_rows(network, runtime, device_specs, 0.0, device_rows, pump_speed_state=pump_speed_state)

    adjacency: Dict[str, List[Tuple[str, str]]] = {node_id: [] for node_id in network.nodes}
    for link_id, rt in runtime.items():
        adjacency.setdefault(rt.link.start_node, []).append((link_id, "start"))
        adjacency.setdefault(rt.link.end_node, []).append((link_id, "end"))
    node_cavity_volume_m3 = {node_id: 0.0 for node_id in network.nodes}
    node_cavity_rate_m3s = {node_id: 0.0 for node_id in network.nodes}
    node_cavity_active = {node_id: False for node_id in network.nodes}
    _record_protection_rows(
        network,
        runtime,
        adjacency,
        protection_specs,
        protection_states,
        0.0,
        dt_s,
        protection_rows,
        update_state=False,
    )

    next_series_s = series_interval_s
    next_profile_s = profile_interval_s
    for step in range(1, step_count + 1):
        t_s = min(step * dt_s, duration_s)
        old_h = {link_id: list(rt.h) for link_id, rt in runtime.items()}
        old_q_left = {link_id: list(rt.q_left or rt.q) for link_id, rt in runtime.items()}
        old_q_right = {link_id: list(rt.q_right or rt.q) for link_id, rt in runtime.items()}
        old_cavity_volume_m3 = _total_cavity_volume(runtime, node_cavity_volume_m3)
        new_h = {link_id: list(rt.h) for link_id, rt in runtime.items()}
        new_q = {link_id: list(rt.q) for link_id, rt in runtime.items()}

        for link_id, rt in runtime.items():
            h0 = old_h[link_id]
            for idx in range(1, rt.segment_count):
                q_left = old_q_right[link_id][idx - 1]
                q_right = old_q_left[link_id][idx + 1]
                cp = h0[idx - 1] + rt.b * q_left - rt.r * q_left * abs(q_left)
                cm = h0[idx + 1] - rt.b * q_right + rt.r * q_right * abs(q_right)
                new_h[link_id][idx] = 0.5 * (cp + cm)
                new_q[link_id][idx] = (cp - cm) / (2.0 * rt.b)

        forced: Dict[Tuple[str, str], Dict[str, Any]] = {}
        check_valve_state: Dict[str, bool] = {}
        for endpoint_key, endpoint_specs in endpoint_device_specs.items():
            link_id, _endpoint = endpoint_key
            rt = runtime[link_id]
            previous_flow = old_q_right[link_id][0] if _endpoint == "start" else old_q_left[link_id][-1]
            forced_flow = previous_flow
            forced_head: Optional[float] = None
            closed = False
            for spec in endpoint_specs:
                if spec.kind == "pump":
                    prev_speed = pump_speed_state.get(spec.device_id)
                    forced_flow, speed, is_closed = pump_forced_flow_m3s(
                        spec.event,
                        rt.link,
                        previous_flow,
                        t_s,
                        previous_speed_ratio=prev_speed,
                        dt_s=dt_s,
                    )
                    pump_speed_state[spec.device_id] = speed
                    closed = closed or is_closed
                    check_valve_state[spec.device_id] = is_closed
                elif spec.kind == "valve":
                    h0 = old_h[link_id]
                    if _endpoint == "start":
                        q_int = old_q_left[link_id][1] if rt.segment_count >= 1 else old_q_left[link_id][0]
                        h_int = h0[1] if rt.segment_count >= 1 else h0[0]
                        characteristic = h_int - rt.b * q_int + rt.r * q_int * abs(q_int)
                        node_id = rt.link.start_node
                    else:
                        q_int = old_q_right[link_id][-2] if rt.segment_count >= 1 else old_q_right[link_id][-1]
                        h_int = h0[-2] if rt.segment_count >= 1 else h0[-1]
                        characteristic = h_int + rt.b * q_int - rt.r * q_int * abs(q_int)
                        node_id = rt.link.end_node
                    external_head = _as_float(
                        spec.event.metadata.get("external_head_m", spec.event.metadata.get("downstream_head_m")),
                        network.nodes[node_id].elevation_m,
                    )
                    _opening, _conductance, loss_k = valve_loss_coefficient(spec.event, t_s)
                    forced_flow, forced_head = solve_terminal_valve_boundary(
                        characteristic_head_m=characteristic,
                        b=rt.b,
                        area_m2=rt.link.area_m2,
                        external_head_m=external_head,
                        loss_coefficient=loss_k,
                        endpoint=_endpoint,
                    )
            forced[endpoint_key] = {"flow_m3s": forced_flow, "head_m": forced_head, "closed": closed}

        for node_id, endpoints in adjacency.items():
            node = network.nodes[node_id]
            fixed_head = node.fixed_head_m
            terms: List[Tuple[str, str, float, float]] = []
            forced_leave = 0.0
            for link_id, endpoint in endpoints:
                rt = runtime[link_id]
                h0 = old_h[link_id]
                if endpoint == "start":
                    q_int = old_q_left[link_id][1] if rt.segment_count >= 1 else old_q_left[link_id][0]
                    h_int = h0[1] if rt.segment_count >= 1 else h0[0]
                    characteristic = h_int - rt.b * q_int + rt.r * q_int * abs(q_int)
                else:
                    q_int = old_q_right[link_id][-2] if rt.segment_count >= 1 else old_q_right[link_id][-1]
                    h_int = h0[-2] if rt.segment_count >= 1 else h0[-1]
                    characteristic = h_int + rt.b * q_int - rt.r * q_int * abs(q_int)
                device_factor = 1.0
                for spec in link_device_specs.get(link_id, []):
                    _opening, conductance_factor = valve_conductance_factor(spec.event, t_s)
                    device_factor *= conductance_factor
                conductance = max(device_factor, 1.0e-4)
                if (link_id, endpoint) in forced:
                    q_link = forced[(link_id, endpoint)]["flow_m3s"]
                    forced_leave += q_link if endpoint == "start" else -q_link
                    continue
                terms.append((link_id, endpoint, characteristic, conductance))

            if fixed_head is not None:
                common_head = fixed_head
            elif terms:
                common_head = _solve_node_head_with_protection(
                    terms,
                    runtime,
                    node,
                    forced_leave,
                    protection_by_node.get(node_id, []),
                    protection_states,
                    t_s,
                )
            elif endpoints:
                common_head = node.elevation_m
            else:
                continue

            if (
                cavitation_model == "dvcm"
                and fixed_head is None
                and len(endpoints) > 1
                and terms
                and not protection_by_node.get(node_id)
            ):
                common_head, node_volume, node_rate, node_active = _node_dvcm_head(
                    node=node,
                    terms=terms,
                    runtime=runtime,
                    regular_head_m=common_head,
                    forced_leave_m3s=forced_leave,
                    old_volume_m3=node_cavity_volume_m3[node_id],
                    old_rate_m3s=node_cavity_rate_m3s[node_id],
                    was_active=node_cavity_active[node_id],
                    vapor_pressure_pa=vapor_pressure_pa,
                    volume_tolerance_m3=cavity_volume_tolerance_m3,
                    t_s=t_s,
                    dt_s=dt_s,
                    rejoin_cfg=rejoin_cfg,
                    cavitation_rows=cavitation_rows,
                )
                node_cavity_volume_m3[node_id] = node_volume
                node_cavity_rate_m3s[node_id] = node_rate
                node_cavity_active[node_id] = node_active

            for link_id, endpoint, characteristic, conductance in terms:
                rt = runtime[link_id]
                if endpoint == "start":
                    q_link = conductance * (common_head - characteristic) / rt.b
                    new_h[link_id][0] = common_head
                    new_q[link_id][0] = q_link
                else:
                    q_link = conductance * (characteristic - common_head) / rt.b
                    new_h[link_id][-1] = common_head
                    new_q[link_id][-1] = q_link

            for link_id, endpoint in endpoints:
                if (link_id, endpoint) not in forced:
                    continue
                rt = runtime[link_id]
                q_link = forced[(link_id, endpoint)]["flow_m3s"]
                forced_head = forced[(link_id, endpoint)].get("head_m")
                if endpoint == "start":
                    q_int = old_q_left[link_id][1] if rt.segment_count >= 1 else old_q_left[link_id][0]
                    h_int = old_h[link_id][1] if rt.segment_count >= 1 else old_h[link_id][0]
                    characteristic = h_int - rt.b * q_int + rt.r * q_int * abs(q_int)
                    boundary_head = characteristic + rt.b * q_link
                    new_h[link_id][0] = forced_head if forced_head is not None else (common_head if len(endpoints) > 1 else boundary_head)
                    new_q[link_id][0] = q_link
                else:
                    q_int = old_q_right[link_id][-2] if rt.segment_count >= 1 else old_q_right[link_id][-1]
                    h_int = old_h[link_id][-2] if rt.segment_count >= 1 else old_h[link_id][-1]
                    characteristic = h_int + rt.b * q_int - rt.r * q_int * abs(q_int)
                    boundary_head = characteristic - rt.b * q_link
                    new_h[link_id][-1] = forced_head if forced_head is not None else (common_head if len(endpoints) > 1 else boundary_head)
                    new_q[link_id][-1] = q_link

        protection_activations = _apply_protection_head_limits(
            network,
            runtime,
            adjacency,
            new_h,
            new_q,
            old_h,
            old_q_left,
            old_q_right,
            protection_by_node,
            protection_states,
            t_s,
        )

        endpoint_dvcm_boundaries: Dict[Tuple[str, int], Dict[str, Any]] = {}
        if cavitation_model == "dvcm":
            for (link_id, endpoint), values in forced.items():
                rt = runtime[link_id]
                node_id = rt.link.start_node if endpoint == "start" else rt.link.end_node
                if (
                    network.nodes[node_id].fixed_head_m is not None
                    or len(adjacency.get(node_id, [])) != 1
                    or protection_by_node.get(node_id)
                    or values.get("head_m") is not None
                ):
                    continue
                point_index = 0 if endpoint == "start" else rt.segment_count
                endpoint_dvcm_boundaries[(link_id, point_index)] = {
                    "endpoint": endpoint,
                    "external_flow_m3s": values.get("flow_m3s"),
                    "node_id": node_id,
                }

        _enforce_cavitation(
            network=network,
            runtime=runtime,
            old_h=old_h,
            old_q_left=old_q_left,
            old_q_right=old_q_right,
            new_h=new_h,
            new_q=new_q,
            t_s=t_s,
            dt_s=dt_s,
            vapor_pressure_pa=vapor_pressure_pa,
            cavitation_model=cavitation_model,
            cavity_volume_tolerance_m3=cavity_volume_tolerance_m3,
            rejoin_cfg=rejoin_cfg,
            endpoint_dvcm_boundaries=endpoint_dvcm_boundaries,
            cavitation_rows=cavitation_rows,
        )

        for link_id, rt in runtime.items():
            rt.h = new_h[link_id]
            rt.q = new_q[link_id]

        mass_balance_rows.append(
            _mass_balance_row(
                network,
                runtime,
                adjacency,
                old_h,
                old_cavity_volume_m3,
                node_cavity_volume_m3,
                node_cavity_rate_m3s,
                protection_by_node,
                protection_states,
                protection_activations,
                forced,
                t_s,
                dt_s,
                cavitation_rows,
                previous_row=mass_balance_rows[-1] if mass_balance_rows else None,
            )
        )
        _update_envelopes(network, runtime, t_s, node_env, link_env)
        if t_s + 1.0e-9 >= next_series_s or step == step_count:
            _record_timeseries(network, runtime, t_s, monitor_nodes, monitor_links, node_rows, link_rows)
            next_series_s += series_interval_s
        if profile_links and (t_s + 1.0e-9 >= next_profile_s or step == step_count):
            _record_profiles(network, runtime, t_s, profile_links, profile_rows)
            next_profile_s += profile_interval_s
        _record_device_rows(network, runtime, device_specs, t_s, device_rows, check_valve_state, pump_speed_state)
        _record_protection_rows(
            network,
            runtime,
            adjacency,
            protection_specs,
            protection_states,
            t_s,
            dt_s,
            protection_rows,
            update_state=True,
            activation_overrides=protection_activations,
        )

    vapor_risk_threshold_pa = vapor_pressure_pa + 1.0e-6
    for node_id, env in node_env.items():
        if env["min_pressure_pa"] <= vapor_risk_threshold_pa:
            warnings.append(
                {
                    "type": "low_pressure",
                    "node_id": node_id,
                    "min_pressure_pa": env["min_pressure_pa"],
                    "time_s": env["min_pressure_time_s"],
                    "threshold_pa": vapor_pressure_pa,
                }
            )

    output_dir.mkdir(parents=True, exist_ok=True)
    node_series_path = output_dir / "transient-node-timeseries.csv"
    link_series_path = output_dir / "transient-link-timeseries.csv"
    node_env_path = output_dir / "transient-node-envelopes.csv"
    link_env_path = output_dir / "transient-link-envelopes.csv"
    profile_path = output_dir / "transient-profiles.csv"
    device_series_path = output_dir / "transient-device-timeseries.csv"
    device_env_path = output_dir / "transient-device-envelopes.csv"
    protection_series_path = output_dir / "transient-protection-timeseries.csv"
    protection_env_path = output_dir / "transient-protection-envelopes.csv"
    cavitation_path = output_dir / "transient-cavitation.csv"
    mass_balance_path = output_dir / "transient-mass-balance.csv"
    report_path = output_dir / "transient-report.json"

    _write_csv(node_series_path, node_rows, ["time_s", "node_id", "tp_id", "head_m", "pressure_pa"])
    _write_csv(
        link_series_path,
        link_rows,
        [
            "time_s",
            "link_id",
            "tp_id",
            "kind",
            "flow_m3s",
            "velocity_mps",
            "head_start_m",
            "head_end_m",
            "pressure_start_pa",
            "pressure_end_pa",
        ],
    )
    _write_csv(
        node_env_path,
        list(node_env.values()),
        [
            "node_id",
            "tp_id",
            "min_head_m",
            "min_head_time_s",
            "max_head_m",
            "max_head_time_s",
            "min_pressure_pa",
            "min_pressure_time_s",
            "max_pressure_pa",
            "max_pressure_time_s",
        ],
    )
    _write_csv(
        link_env_path,
        list(link_env.values()),
        [
            "link_id",
            "tp_id",
            "kind",
            "min_flow_m3s",
            "min_flow_time_s",
            "max_flow_m3s",
            "max_flow_time_s",
            "min_velocity_mps",
            "min_velocity_time_s",
            "max_velocity_mps",
            "max_velocity_time_s",
            "min_start_pressure_pa",
            "max_start_pressure_pa",
            "min_end_pressure_pa",
            "max_end_pressure_pa",
        ],
    )
    _write_csv(
        profile_path,
        profile_rows,
        ["time_s", "link_id", "tp_id", "x_m", "head_m", "flow_m3s", "velocity_mps"],
    )
    _write_csv(
        device_series_path,
        device_rows,
        [
            "time_s",
            "device_id",
            "event_type",
            "kind",
            "link_id",
            "tp_id",
            "boundary",
            "opening",
            "conductance_factor",
            "loss_coefficient",
            "speed_ratio",
            "pump_head_m",
            "flow_m3s",
            "head_start_m",
            "head_end_m",
            "pressure_start_pa",
            "pressure_end_pa",
            "check_valve_closed",
            "reverse_flow",
        ],
    )
    _write_csv(
        protection_series_path,
        protection_rows,
        [
            "time_s",
            "device_id",
            "kind",
            "node_id",
            "tp_id",
            "active",
            "node_head_m",
            "node_pressure_pa",
            "flow_leave_m3s",
            "relief_flow_m3s",
            "air_flow_m3s",
            "set_head_m",
            "open_head_m",
            "tank_head_m",
            "tank_level_m",
        ],
    )
    _write_csv(
        cavitation_path,
        cavitation_rows,
        [
            "time_s",
            "link_id",
            "node_id",
            "tp_id",
            "point_index",
            "x_m",
            "location_type",
            "phase",
            "elevation_m",
            "head_before_m",
            "vapor_head_m",
            "head_deficit_m",
            "q_in_m3s",
            "q_out_m3s",
            "flow_imbalance_m3s",
            "volume_change_m3",
            "continuity_residual_m3",
            "collapse_fraction",
            "collapse_time_s",
            "cavity_volume_m3",
            "approx_cavity_volume_m3",
            "rejoin_model",
            "rejoin_flow_convergence_m3s",
            "rejoin_raw_delta_head_m",
            "rejoin_applied_delta_head_m",
            "rejoin_head_m",
            "rejoin_pressure_pa",
            "rejoin_limited",
        ],
    )
    _write_csv(
        mass_balance_path,
        mass_balance_rows,
        [
            "time_s",
            "boundary_inflow_m3s",
            "demand_outflow_m3s",
            "protection_outflow_m3s",
            "elastic_storage_change_m3",
            "cavity_volume_change_m3",
            "total_cavity_volume_m3",
            "net_flow_volume_m3",
            "stored_water_change_m3",
            "global_residual_m3",
            "global_relative_error_pct",
            "max_junction_residual_m3s",
            "rms_junction_residual_m3s",
            "cavity_continuity_residual_m3",
        ],
    )
    device_envelope_rows = device_envelopes(device_rows)
    protection_envelope_rows = protection_envelopes(protection_rows)
    _write_csv(
        device_env_path,
        device_envelope_rows,
        [
            "device_id",
            "event_type",
            "kind",
            "link_id",
            "tp_id",
            "min_flow_m3s",
            "min_flow_time_s",
            "max_flow_m3s",
            "max_flow_time_s",
            "max_abs_dp_pa",
            "max_abs_dp_time_s",
            "check_valve_closed_time_s",
        ],
    )
    _write_csv(
        protection_env_path,
        protection_envelope_rows,
        [
            "device_id",
            "kind",
            "node_id",
            "tp_id",
            "active_count",
            "first_active_time_s",
            "max_abs_flow_m3s",
            "max_abs_flow_time_s",
            "min_node_head_m",
            "max_node_head_m",
            "final_tank_head_m",
            "final_tank_level_m",
        ],
    )

    max_node = max(node_env.values(), key=lambda item: item["max_pressure_pa"])
    min_node = min(node_env.values(), key=lambda item: item["min_pressure_pa"])
    cfl_values = [rt.nominal_cfl for rt in runtime.values()]
    segment_count = sum(rt.segment_count for rt in runtime.values())
    summary = {
        "duration_s": duration_s,
        "dt_s": dt_s,
        "steps": step_count,
        "event_count": len(events),
        "node_count": len(network.nodes),
        "link_count": len(network.links),
        "protection_device_count": len(protection_specs),
        "segment_count": segment_count,
        "max_pressure_pa": max_node["max_pressure_pa"],
        "max_pressure_node_id": max_node["node_id"],
        "max_pressure_time_s": max_node["max_pressure_time_s"],
        "min_pressure_pa": min_node["min_pressure_pa"],
        "min_pressure_node_id": min_node["node_id"],
        "min_pressure_time_s": min_node["min_pressure_time_s"],
        "warning_count": len(warnings),
        "cfl": {
            "method": "wave_speed_adjustment",
            "min_nominal_cfl": min(cfl_values),
            "max_nominal_cfl": max(cfl_values),
        },
    }
    files = {
        "node_timeseries_csv": str(node_series_path),
        "link_timeseries_csv": str(link_series_path),
        "node_envelopes_csv": str(node_env_path),
        "link_envelopes_csv": str(link_env_path),
        "profiles_csv": str(profile_path),
        "device_timeseries_csv": str(device_series_path),
        "device_envelopes_csv": str(device_env_path),
        "protection_timeseries_csv": str(protection_series_path),
        "protection_envelopes_csv": str(protection_env_path),
        "cavitation_csv": str(cavitation_path),
        "mass_balance_csv": str(mass_balance_path),
        "report_json": str(report_path),
    }
    checks = engineering_checks(events, device_rows, list(node_env.values()), vapor_pressure_pa)
    cav_summary = _cavitation_summary(cavitation_rows, dt_s, cavitation_model, rejoin_cfg)
    prot_summary = protection_summary(protection_rows, protection_envelope_rows)
    mass_summary = _mass_balance_summary(mass_balance_rows)
    risk_summary = {
        "low_pressure_warning_count": len(warnings),
        "engineering_check_count": len(checks),
        "reverse_flow_count": sum(1 for row in device_rows if row.get("reverse_flow")),
        "check_valve_closed_count": sum(1 for row in device_rows if row.get("check_valve_closed")),
        "cavitation_location_count": cav_summary["location_count"],
        "cavitation_row_count": cav_summary["row_count"],
        "protection_active_count": prot_summary["active_count"],
        "relief_open_count": prot_summary["relief_open_count"],
        "air_admission_count": prot_summary["air_admission_count"],
        "tank_exchange_count": prot_summary["tank_exchange_count"],
    }
    event_timeline = [
        {
            "type": event.type,
            "target": event.target,
            "start_s": event.start_s,
            "end_s": event.start_s + event.duration_s,
            "duration_s": event.duration_s,
        }
        for event in events
    ]
    validation_metrics = evaluate_validation(
        {
            "summary": summary,
            "node_envelopes": list(node_env.values()),
            "link_envelopes": list(link_env.values()),
            "cavitation_summary": cav_summary,
            "protection_summary": prot_summary,
            "protection_envelopes": protection_envelope_rows,
            "mass_balance_summary": mass_summary,
        },
        cfg.get("validation", {}) if isinstance(cfg.get("validation"), dict) else {},
    )
    report = {
        "summary": summary,
        "node_envelopes": list(node_env.values()),
        "link_envelopes": list(link_env.values()),
        "device_envelopes": device_envelope_rows,
        "protection_envelopes": protection_envelope_rows,
        "profiles": {
            "profile_links": profile_links,
            "profile_interval_s": profile_interval_s,
            "row_count": len(profile_rows),
        },
        "events": [event.metadata for event in events],
        "event_timeline": event_timeline,
        "risk_summary": risk_summary,
        "cavitation_summary": cav_summary,
        "protection_summary": prot_summary,
        "mass_balance_summary": mass_summary,
        "engineering_checks": checks,
        "validation_summary": validation_summary(validation_metrics),
        "validation_metrics": validation_metrics,
        "warnings": warnings,
        "files": files,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
