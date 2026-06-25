from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .models import ATM_PRESSURE_PA, GRAVITY, RHO_WATER, TransientNetwork, TransientNode


@dataclass
class ProtectionDeviceSpec:
    device_id: str
    kind: str
    node_id: str
    metadata: Dict[str, Any]


@dataclass
class ProtectionDeviceState:
    tank_head_m: Optional[float] = None
    tank_level_m: Optional[float] = None


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _head_from_pressure(node: TransientNode, pressure_pa: float) -> float:
    return node.elevation_m + (pressure_pa - ATM_PRESSURE_PA) / (RHO_WATER * GRAVITY)


def _head_from_config(raw: Dict[str, Any], node: TransientNode, keys: Tuple[str, ...], default_head_m: float) -> float:
    for key in keys:
        if raw.get(key) is not None:
            return _as_float(raw.get(key), default_head_m)
    for key in ("set_gauge_pressure_pa", "open_gauge_pressure_pa", "gauge_pressure_pa"):
        if raw.get(key) is not None:
            return _head_from_pressure(node, ATM_PRESSURE_PA + _as_float(raw.get(key), 0.0))
    for key in ("set_pressure_pa", "open_pressure_pa", "inlet_pressure_pa", "vacuum_pressure_pa", "pressure_pa"):
        if raw.get(key) is not None:
            return _head_from_pressure(node, _as_float(raw.get(key), ATM_PRESSURE_PA))
    return default_head_m


def _coefficient(raw: Dict[str, Any], default: float = 0.05) -> float:
    return max(
        _as_float(
            raw.get(
                "conductance_m3s_per_sqrt_m",
                raw.get("flow_coefficient_m3s_per_sqrt_m", raw.get("coefficient_m3s_per_sqrt_m")),
            ),
            default,
        ),
        0.0,
    )


def _max_flow(raw: Dict[str, Any]) -> float:
    return max(_as_float(raw.get("max_flow_m3s"), 1.0e9), 0.0)


def _match_node_ids(network: TransientNetwork, target: str) -> List[str]:
    matches: List[str] = []
    for node_id, node in network.nodes.items():
        if target == node_id or target == str(node.tp_id) or target == str(node.name):
            matches.append(node_id)
    return matches


def _target(raw: Dict[str, Any]) -> str:
    for key in ("node_id", "target_node_id", "target", "tp_id", "target_tp_id", "device_node_id"):
        value = raw.get(key)
        if value is not None:
            return str(value)
    raise ValueError(f"protection device missing node target: {raw}")


def _device_kind(raw: Dict[str, Any]) -> str:
    kind = str(raw.get("type", raw.get("kind", ""))).strip().lower()
    aliases = {
        "surge_relief_valve": "relief_valve",
        "pressure_relief_valve": "relief_valve",
        "prv": "relief_valve",
        "vacuum_breaker": "air_valve",
        "air_release_valve": "air_valve",
        "hydropneumatic_tank": "surge_tank",
        "tank": "surge_tank",
    }
    return aliases.get(kind, kind)


def build_protection_specs(
    network: TransientNetwork,
    raw_devices: Iterable[Dict[str, Any]],
) -> List[ProtectionDeviceSpec]:
    specs: List[ProtectionDeviceSpec] = []
    counters: Dict[str, int] = {}
    for raw in raw_devices:
        if not isinstance(raw, dict):
            continue
        kind = _device_kind(raw)
        if kind not in {"relief_valve", "air_valve", "surge_tank"}:
            raise ValueError(f"unsupported protection device type: {kind!r}")
        node_ids = _match_node_ids(network, _target(raw))
        if not node_ids:
            raise ValueError(f"protection device target node not found: {_target(raw)}")
        for node_id in node_ids:
            counters[kind] = counters.get(kind, 0) + 1
            device_id = str(raw.get("device_id") or f"{kind}:{node_id}:{counters[kind]}")
            specs.append(ProtectionDeviceSpec(device_id=device_id, kind=kind, node_id=node_id, metadata=dict(raw)))
    return specs


def initial_protection_states(
    specs: Iterable[ProtectionDeviceSpec],
    network: TransientNetwork,
    node_initial_heads: Callable[[str], float],
) -> Dict[str, ProtectionDeviceState]:
    states: Dict[str, ProtectionDeviceState] = {}
    for spec in specs:
        state = ProtectionDeviceState()
        if spec.kind == "surge_tank":
            raw = spec.metadata
            node = network.nodes[spec.node_id]
            initial_head = _as_float(raw.get("initial_head_m"), node_initial_heads(spec.node_id))
            if raw.get("initial_level_m") is not None:
                initial_head = node.elevation_m + _as_float(raw.get("initial_level_m"), initial_head - node.elevation_m)
            state.tank_head_m = initial_head
            state.tank_level_m = initial_head - node.elevation_m
        states[spec.device_id] = state
    return states


def protection_flow_leave_m3s(
    spec: ProtectionDeviceSpec,
    state: ProtectionDeviceState,
    node: TransientNode,
    head_m: float,
    t_s: float,
) -> Tuple[float, bool, Dict[str, Any]]:
    raw = spec.metadata
    start_s = _as_float(raw.get("start_s"), 0.0)
    end_s = raw.get("end_s")
    if t_s < start_s or (end_s is not None and t_s > _as_float(end_s, t_s)):
        return 0.0, False, {}

    max_flow = _max_flow(raw)
    if spec.kind == "relief_valve":
        set_head = _head_from_config(raw, node, ("set_head_m", "open_head_m"), node.elevation_m + 30.0)
        excess = head_m - set_head
        if excess <= 0.0:
            return 0.0, False, {"set_head_m": set_head}
        q = min(_coefficient(raw) * math.sqrt(excess), max_flow)
        return q, q > 0.0, {"set_head_m": set_head, "head_excess_m": excess}

    if spec.kind == "air_valve":
        open_head = _head_from_config(raw, node, ("open_head_m", "inlet_head_m"), node.elevation_m)
        deficit = open_head - head_m
        if deficit <= 0.0:
            return 0.0, False, {"open_head_m": open_head}
        q_air = min(_coefficient(raw) * math.sqrt(deficit), max_flow)
        return -q_air, q_air > 0.0, {"open_head_m": open_head, "head_deficit_m": deficit, "air_flow_m3s": q_air}

    tank_head = state.tank_head_m
    if tank_head is None:
        tank_head = _as_float(raw.get("initial_head_m"), head_m)
        state.tank_head_m = tank_head
        state.tank_level_m = tank_head - node.elevation_m
    diff = head_m - tank_head
    if abs(diff) <= 1.0e-9:
        return 0.0, False, {"tank_head_m": tank_head, "tank_level_m": state.tank_level_m}
    q = _coefficient(raw, default=0.1) * math.sqrt(abs(diff))
    q = min(q, max_flow) * (1.0 if diff > 0.0 else -1.0)
    min_level = raw.get("min_level_m")
    max_level = raw.get("max_level_m")
    level = state.tank_level_m if state.tank_level_m is not None else tank_head - node.elevation_m
    if min_level is not None and level <= _as_float(min_level) and q < 0.0:
        q = 0.0
    if max_level is not None and level >= _as_float(max_level) and q > 0.0:
        q = 0.0
    return q, abs(q) > 0.0, {"tank_head_m": tank_head, "tank_level_m": level}


def head_limit_for_device(
    spec: ProtectionDeviceSpec,
    node: TransientNode,
) -> Tuple[Optional[float], Optional[float]]:
    raw = spec.metadata
    if str(raw.get("head_control", "clamp")).strip().lower() in {"none", "off"}:
        return None, None
    if spec.kind == "relief_valve":
        set_head = _head_from_config(raw, node, ("set_head_m", "open_head_m"), node.elevation_m + 30.0)
        return None, set_head
    if spec.kind == "air_valve":
        open_head = _head_from_config(raw, node, ("open_head_m", "inlet_head_m"), node.elevation_m)
        return open_head, None
    return None, None


def update_protection_state(
    spec: ProtectionDeviceSpec,
    state: ProtectionDeviceState,
    node: TransientNode,
    flow_leave_m3s: float,
    dt_s: float,
) -> None:
    if spec.kind != "surge_tank":
        return
    raw = spec.metadata
    area = max(_as_float(raw.get("tank_area_m2"), 1.0), 1.0e-9)
    head = state.tank_head_m
    if head is None:
        return
    head += flow_leave_m3s * dt_s / area
    min_level = raw.get("min_level_m")
    max_level = raw.get("max_level_m")
    level = head - node.elevation_m
    if min_level is not None:
        level = max(level, _as_float(min_level))
    if max_level is not None:
        level = min(level, _as_float(max_level))
    state.tank_level_m = level
    state.tank_head_m = node.elevation_m + level


def protection_row(
    spec: ProtectionDeviceSpec,
    state: ProtectionDeviceState,
    node: TransientNode,
    t_s: float,
    head_m: float,
    flow_leave_m3s: float,
    active: bool,
    metrics: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "time_s": t_s,
        "device_id": spec.device_id,
        "kind": spec.kind,
        "node_id": spec.node_id,
        "tp_id": node.tp_id,
        "active": bool(active),
        "node_head_m": head_m,
        "node_pressure_pa": ATM_PRESSURE_PA + (head_m - node.elevation_m) * RHO_WATER * GRAVITY,
        "flow_leave_m3s": flow_leave_m3s,
        "relief_flow_m3s": flow_leave_m3s if spec.kind == "relief_valve" and flow_leave_m3s > 0.0 else 0.0,
        "air_flow_m3s": metrics.get("air_flow_m3s", 0.0),
        "set_head_m": metrics.get("set_head_m"),
        "open_head_m": metrics.get("open_head_m"),
        "tank_head_m": state.tank_head_m,
        "tank_level_m": state.tank_level_m,
    }


def protection_envelopes(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["device_id"]), []).append(row)
    envelopes: List[Dict[str, Any]] = []
    for device_id, items in grouped.items():
        max_abs = max(items, key=lambda item: abs(_as_float(item.get("flow_leave_m3s"))))
        active_rows = [item for item in items if item.get("active")]
        min_head = min(items, key=lambda item: _as_float(item.get("node_head_m")))
        max_head = max(items, key=lambda item: _as_float(item.get("node_head_m")))
        envelopes.append(
            {
                "device_id": device_id,
                "kind": items[0].get("kind"),
                "node_id": items[0].get("node_id"),
                "tp_id": items[0].get("tp_id"),
                "active_count": len(active_rows),
                "first_active_time_s": active_rows[0].get("time_s") if active_rows else None,
                "max_abs_flow_m3s": abs(_as_float(max_abs.get("flow_leave_m3s"))),
                "max_abs_flow_time_s": max_abs.get("time_s"),
                "min_node_head_m": min_head.get("node_head_m"),
                "max_node_head_m": max_head.get("node_head_m"),
                "final_tank_head_m": items[-1].get("tank_head_m"),
                "final_tank_level_m": items[-1].get("tank_level_m"),
            }
        )
    return envelopes


def protection_summary(rows: List[Dict[str, Any]], envelopes: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "device_count": len(envelopes),
        "active_count": sum(1 for row in rows if row.get("active")),
        "relief_open_count": sum(1 for row in rows if row.get("kind") == "relief_valve" and row.get("active")),
        "air_admission_count": sum(1 for row in rows if row.get("kind") == "air_valve" and row.get("active")),
        "tank_exchange_count": sum(1 for row in rows if row.get("kind") == "surge_tank" and row.get("active")),
        "max_abs_flow_m3s": max([_as_float(env.get("max_abs_flow_m3s")) for env in envelopes] or [0.0]),
    }
