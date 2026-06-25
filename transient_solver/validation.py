from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from .models import ATM_PRESSURE_PA, GRAVITY, RHO_WATER


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def relative_error_pct(actual: float, expected: float) -> Optional[float]:
    if abs(expected) <= 1.0e-12:
        return None
    return (actual - expected) / expected * 100.0


def absolute_error(actual: float, expected: float) -> float:
    return actual - expected


def joukowsky_peak_pressure_pa(
    initial_head_m: float,
    initial_flow_m3s: float,
    diameter_m: float,
    wave_speed_mps: float,
    elevation_m: float = 0.0,
) -> Dict[str, float]:
    area = math.pi * diameter_m * diameter_m / 4.0
    velocity = initial_flow_m3s / area
    delta_head = wave_speed_mps * velocity / GRAVITY
    peak_head = initial_head_m + delta_head
    peak_pressure = ATM_PRESSURE_PA + (peak_head - elevation_m) * RHO_WATER * GRAVITY
    return {
        "area_m2": area,
        "velocity_mps": velocity,
        "delta_head_m": delta_head,
        "peak_head_m": peak_head,
        "peak_pressure_pa": peak_pressure,
    }


def evaluate_validation(result: Dict[str, Any], validation_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    cases = validation_cfg.get("cases", [])
    if not isinstance(cases, list):
        return []
    metrics: List[Dict[str, Any]] = []
    node_env = {str(item.get("node_id")): item for item in result.get("node_envelopes", [])}
    link_env = {str(item.get("link_id")): item for item in result.get("link_envelopes", [])}
    protection_env = {str(item.get("device_id")): item for item in result.get("protection_envelopes", [])}
    summary = result.get("summary", {})
    cavitation_summary = result.get("cavitation_summary", {})
    protection_summary = result.get("protection_summary", {})
    mass_balance_summary = result.get("mass_balance_summary", {})

    for case in cases:
        if not isinstance(case, dict):
            continue
        metric_type = str(case.get("type", "")).strip().lower()
        metric: Dict[str, Any] = {
            "type": metric_type,
            "name": case.get("name") or metric_type,
            "passed": None,
        }
        tolerance_pct = _as_float(case.get("tolerance_pct"), 1.0)
        tolerance_abs = _as_float(case.get("tolerance_abs"), 0.0)

        if metric_type == "joukowsky_peak":
            node_id = str(case.get("node_id", ""))
            expected = joukowsky_peak_pressure_pa(
                initial_head_m=_as_float(case.get("initial_head_m"), 0.0),
                initial_flow_m3s=_as_float(case.get("initial_flow_m3s"), 0.0),
                diameter_m=_as_float(case.get("diameter_m"), 1.0),
                wave_speed_mps=_as_float(case.get("wave_speed_mps"), 1000.0),
                elevation_m=_as_float(case.get("elevation_m"), 0.0),
            )
            actual = _as_float(node_env.get(node_id, {}).get("max_pressure_pa"), 0.0)
            err_abs = absolute_error(actual, expected["peak_pressure_pa"])
            err_pct = relative_error_pct(actual, expected["peak_pressure_pa"])
            metric.update(
                {
                    "node_id": node_id,
                    "expected_pressure_pa": expected["peak_pressure_pa"],
                    "actual_pressure_pa": actual,
                    "absolute_error_pa": err_abs,
                    "relative_error_pct": err_pct,
                    "expected_delta_head_m": expected["delta_head_m"],
                    "passed": abs(err_pct or 0.0) <= tolerance_pct,
                }
            )
        elif metric_type == "wave_arrival_time":
            expected = _as_float(case.get("expected_time_s"), 0.0)
            actual = _as_float(case.get("actual_time_s", summary.get("max_pressure_time_s")), 0.0)
            err_abs = absolute_error(actual, expected)
            metric.update(
                {
                    "expected_time_s": expected,
                    "actual_time_s": actual,
                    "absolute_error_s": err_abs,
                    "passed": abs(err_abs) <= tolerance_abs,
                }
            )
        elif metric_type == "pressure_bound":
            node_id = str(case.get("node_id", ""))
            env = node_env.get(node_id, {})
            max_allowed = case.get("max_pressure_pa")
            min_allowed = case.get("min_pressure_pa")
            actual_max = _as_float(env.get("max_pressure_pa"), 0.0)
            actual_min = _as_float(env.get("min_pressure_pa"), 0.0)
            passed = True
            if max_allowed is not None:
                passed = passed and actual_max <= _as_float(max_allowed)
            if min_allowed is not None:
                passed = passed and actual_min >= _as_float(min_allowed)
            metric.update(
                {
                    "node_id": node_id,
                    "actual_max_pressure_pa": actual_max,
                    "actual_min_pressure_pa": actual_min,
                    "max_pressure_pa": max_allowed,
                    "min_pressure_pa": min_allowed,
                    "passed": passed,
                }
            )
        elif metric_type in {"cavitation_clamp", "vapor_pressure_clamp"}:
            node_id = str(case.get("node_id", ""))
            vapor_pressure_pa = _as_float(case.get("vapor_pressure_pa"), 2339.0)
            lower_tolerance_abs = _as_float(case.get("tolerance_abs"), 1.0)
            upper_tolerance_abs = _as_float(case.get("upper_tolerance_abs"), lower_tolerance_abs)
            min_row_count = int(_as_float(case.get("min_row_count"), 1.0))
            actual_min = _as_float(node_env.get(node_id, {}).get("min_pressure_pa"), 0.0)
            row_count = int(_as_float(cavitation_summary.get("row_count"), 0.0))
            passed = (
                actual_min >= vapor_pressure_pa - lower_tolerance_abs
                and actual_min <= vapor_pressure_pa + upper_tolerance_abs
                and row_count >= min_row_count
            )
            metric.update(
                {
                    "node_id": node_id,
                    "vapor_pressure_pa": vapor_pressure_pa,
                    "actual_min_pressure_pa": actual_min,
                    "absolute_error_pa": actual_min - vapor_pressure_pa,
                    "cavitation_row_count": row_count,
                    "min_row_count": min_row_count,
                    "passed": passed,
                }
            )
        elif metric_type == "cavitation_lifecycle":
            min_formed = int(_as_float(case.get("min_formed_count"), 1.0))
            min_collapsed = int(_as_float(case.get("min_collapse_count"), 1.0))
            min_endpoint_formed = int(_as_float(case.get("min_endpoint_formed_count"), 0.0))
            min_node_formed = int(_as_float(case.get("min_node_formed_count"), 0.0))
            min_node_collapsed = int(_as_float(case.get("min_node_collapse_count"), 0.0))
            min_volume = _as_float(case.get("min_max_cavity_volume_m3"), 0.0)
            formed = int(_as_float(cavitation_summary.get("formed_count"), 0.0))
            collapsed = int(_as_float(cavitation_summary.get("collapse_count"), 0.0))
            endpoint_formed = int(_as_float(cavitation_summary.get("endpoint_formed_count"), 0.0))
            node_formed = int(_as_float(cavitation_summary.get("node_formed_count"), 0.0))
            node_collapsed = int(_as_float(cavitation_summary.get("node_collapse_count"), 0.0))
            max_volume = _as_float(cavitation_summary.get("max_cavity_volume_m3"), 0.0)
            metric.update(
                {
                    "formed_count": formed,
                    "min_formed_count": min_formed,
                    "collapse_count": collapsed,
                    "min_collapse_count": min_collapsed,
                    "endpoint_formed_count": endpoint_formed,
                    "min_endpoint_formed_count": min_endpoint_formed,
                    "node_formed_count": node_formed,
                    "min_node_formed_count": min_node_formed,
                    "node_collapse_count": node_collapsed,
                    "min_node_collapse_count": min_node_collapsed,
                    "max_cavity_volume_m3": max_volume,
                    "min_max_cavity_volume_m3": min_volume,
                    "passed": (
                        formed >= min_formed
                        and collapsed >= min_collapsed
                        and endpoint_formed >= min_endpoint_formed
                        and node_formed >= min_node_formed
                        and node_collapsed >= min_node_collapsed
                        and max_volume >= min_volume
                    ),
                }
            )
        elif metric_type == "flow_reduction":
            link_id = str(case.get("link_id", ""))
            initial = _as_float(case.get("initial_flow_m3s"), 0.0)
            expected_max = _as_float(case.get("max_final_flow_m3s"), initial)
            actual_min_abs = min(abs(_as_float(link_env.get(link_id, {}).get("min_flow_m3s"), 0.0)), abs(_as_float(link_env.get(link_id, {}).get("max_flow_m3s"), 0.0)))
            metric.update(
                {
                    "link_id": link_id,
                    "initial_flow_m3s": initial,
                    "actual_min_abs_flow_m3s": actual_min_abs,
                    "max_final_flow_m3s": expected_max,
                    "passed": actual_min_abs <= expected_max,
                }
            )
        elif metric_type == "protection_activation":
            device_id = str(case.get("device_id", ""))
            min_active_count = int(_as_float(case.get("min_active_count"), 1.0))
            min_max_abs_flow = _as_float(case.get("min_max_abs_flow_m3s"), 0.0)
            if device_id:
                env = protection_env.get(device_id, {})
                active_count = int(_as_float(env.get("active_count"), 0.0))
                max_abs_flow = _as_float(env.get("max_abs_flow_m3s"), 0.0)
            else:
                active_count = int(_as_float(protection_summary.get("active_count"), 0.0))
                max_abs_flow = _as_float(protection_summary.get("max_abs_flow_m3s"), 0.0)
            metric.update(
                {
                    "device_id": device_id or None,
                    "active_count": active_count,
                    "min_active_count": min_active_count,
                    "max_abs_flow_m3s": max_abs_flow,
                    "min_max_abs_flow_m3s": min_max_abs_flow,
                    "passed": active_count >= min_active_count and max_abs_flow >= min_max_abs_flow,
                }
            )
        elif metric_type == "mass_balance":
            max_global_residual = _as_float(mass_balance_summary.get("max_global_residual_m3"), 0.0)
            max_junction_residual = _as_float(mass_balance_summary.get("max_junction_residual_m3s"), 0.0)
            max_cavity_residual = _as_float(
                mass_balance_summary.get("max_cavity_continuity_residual_m3"), 0.0
            )
            allowed_global = _as_float(case.get("max_global_residual_m3"), float("inf"))
            allowed_junction = _as_float(case.get("max_junction_residual_m3s"), float("inf"))
            allowed_cavity = _as_float(case.get("max_cavity_continuity_residual_m3"), float("inf"))
            metric.update(
                {
                    "max_global_residual_m3": max_global_residual,
                    "allowed_global_residual_m3": allowed_global,
                    "max_junction_residual_m3s": max_junction_residual,
                    "allowed_junction_residual_m3s": allowed_junction,
                    "max_cavity_continuity_residual_m3": max_cavity_residual,
                    "allowed_cavity_continuity_residual_m3": allowed_cavity,
                    "passed": (
                        max_global_residual <= allowed_global
                        and max_junction_residual <= allowed_junction
                        and max_cavity_residual <= allowed_cavity
                    ),
                }
            )
        elif metric_type == "rejoin_pressure_bound":
            min_rejoin_events = int(_as_float(case.get("min_rejoin_event_count"), 1.0))
            min_impulses = int(_as_float(case.get("min_rejoin_impulse_count"), 0.0))
            min_delta = _as_float(case.get("min_rejoin_delta_head_m"), 0.0)
            max_delta = _as_float(case.get("max_rejoin_delta_head_m"), float("inf"))
            max_pressure = _as_float(case.get("max_rejoin_pressure_pa"), float("inf"))
            rejoin_events = int(_as_float(cavitation_summary.get("rejoin_event_count"), 0.0))
            impulses = int(_as_float(cavitation_summary.get("rejoin_impulse_count"), 0.0))
            actual_delta = _as_float(cavitation_summary.get("max_rejoin_delta_head_m"), 0.0)
            actual_pressure = _as_float(cavitation_summary.get("max_rejoin_pressure_pa"), 0.0)
            metric.update(
                {
                    "rejoin_model": cavitation_summary.get("rejoin_model"),
                    "rejoin_event_count": rejoin_events,
                    "min_rejoin_event_count": min_rejoin_events,
                    "rejoin_impulse_count": impulses,
                    "min_rejoin_impulse_count": min_impulses,
                    "max_rejoin_delta_head_m": actual_delta,
                    "min_rejoin_delta_head_m": min_delta,
                    "allowed_rejoin_delta_head_m": max_delta,
                    "max_rejoin_pressure_pa": actual_pressure,
                    "allowed_rejoin_pressure_pa": max_pressure,
                    "passed": (
                        rejoin_events >= min_rejoin_events
                        and impulses >= min_impulses
                        and actual_delta >= min_delta
                        and actual_delta <= max_delta
                        and actual_pressure <= max_pressure
                    ),
                }
            )
        else:
            metric.update({"passed": False, "message": f"unsupported validation metric: {metric_type}"})
        metrics.append(metric)
    return metrics


def validation_summary(metrics: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(metrics)
    passed = sum(1 for item in metrics if item.get("passed") is True)
    failed = sum(1 for item in metrics if item.get("passed") is False)
    return {"total": total, "passed": passed, "failed": failed}
