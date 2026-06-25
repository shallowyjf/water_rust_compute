from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import epanet_adapter

from .models import ATM_PRESSURE_PA, GRAVITY, RHO_WATER, TransientLink, TransientNetwork, TransientNode


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _diameter_m_from_pipe(pipe: Dict[str, Any]) -> float:
    inside = _as_float(pipe.get("inside"), 0.1)
    if inside > 10.0:
        return max(inside * 0.001, 0.01)
    return max(inside, 0.01)


def _pipe_roughness_m(pipe: Dict[str, Any]) -> float:
    return max(_as_float(pipe.get("roughness"), 0.001) * 0.001, 1.0e-6)


def _pressure_pa_to_head_m(pressure_pa: float, elevation_m: float) -> float:
    return elevation_m + (pressure_pa - ATM_PRESSURE_PA) / (RHO_WATER * GRAVITY)


def _flow_m3s_from_mass_kg_s(mass_kg_s: float) -> float:
    return mass_kg_s / RHO_WATER


def _friction_factor(headloss_m: float, length_m: float, diameter_m: float, flow_m3s: float) -> float:
    if length_m <= 0.0 or diameter_m <= 0.0 or abs(flow_m3s) <= 1.0e-12:
        return 0.02
    area = 3.141592653589793 * diameter_m * diameter_m / 4.0
    velocity = flow_m3s / area
    if abs(velocity) <= 1.0e-12:
        return 0.02
    value = headloss_m * 2.0 * GRAVITY * diameter_m / (length_m * velocity * velocity)
    if value <= 0.0 or value > 0.2:
        return 0.02
    return max(value, 0.005)


def _node_id(conn_code: Any) -> str:
    return f"N{int(conn_code)}"


def _normalize_request_data(request_data: Dict[str, Any]) -> Dict[str, Any]:
    # Use the existing adapter's normalizer through build_epanet_input where possible.
    # This local shape is only for fallback/simple-model initialization.
    raw = request_data.get("calculate_param", {})
    return {
        "sources": raw.get("sources", []),
        "sinks": raw.get("sinks", []),
        "pipes": raw.get("pipes", []),
        "valves": raw.get("valve_on_offs", []),
        "boosters": raw.get("booster_dps", []),
    }


def build_network_from_epanet(
    request_data: Dict[str, Any],
    dll_path: Path,
    run_dir: Path,
    default_wave_speed_mps: float,
    wave_speed_by_tp_id: Optional[Dict[str, float]] = None,
) -> TransientNetwork:
    run_dir.mkdir(parents=True, exist_ok=True)
    inp_path = run_dir / "model.inp"
    rpt_path = run_dir / "model.rpt"
    out_path = run_dir / "model.out"
    meta_path = run_dir / "meta.json"
    snapshot_path = run_dir / "initial_snapshot.json"

    meta = epanet_adapter.build_epanet_input(request_data, inp_path, meta_path)
    engine = epanet_adapter.LegacyEpanetDll(dll_path)
    engine.run_project(inp_path, rpt_path, out_path)
    node_ids = meta["all_node_ids"]
    link_ids = sorted(meta["link_entries"].keys())
    snapshot = engine.extract_final_snapshot(inp_path, rpt_path, out_path, node_ids, link_ids)
    snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    return build_network_from_adapter_state(meta, snapshot, default_wave_speed_mps, wave_speed_by_tp_id)


def build_network_from_adapter_state(
    meta: Dict[str, Any],
    snapshot: Dict[str, Any],
    default_wave_speed_mps: float,
    wave_speed_by_tp_id: Optional[Dict[str, float]] = None,
) -> TransientNetwork:
    wave_speed_by_tp_id = wave_speed_by_tp_id or {}
    nodes: Dict[str, TransientNode] = {}
    source_nodes = {f"N{int(c)}" for c in meta.get("source_conn", [])}
    node_elevation = meta.get("node_elevation", {})

    for node_id in meta.get("all_node_ids", []):
        conn_code = node_id[1:] if node_id.startswith("N") else node_id
        elev = _as_float(node_elevation.get(str(conn_code)), 0.0)
        head = _as_float(snapshot.get("nodes", {}).get(node_id, {}).get("head_m"), elev)
        nodes[node_id] = TransientNode(
            id=node_id,
            elevation_m=elev,
            fixed_head_m=head if node_id in source_nodes else None,
        )

    alias = {str(k): int(v) for k, v in meta.get("conn_alias", {}).items()}
    request = meta.get("request", {})
    for sink in request.get("SinkList", []):
        raw_conn = int(sink.get("conn_code_1"))
        mapped = alias.get(str(raw_conn), raw_conn)
        node_id = _node_id(mapped)
        node = nodes.setdefault(node_id, TransientNode(id=node_id))
        node.demand_m3s += _flow_m3s_from_mass_kg_s(_as_float(sink.get("m"), 0.0))
        node.tp_id = sink.get("tp_id")
        node.name = sink.get("name")

    links: Dict[str, TransientLink] = {}
    for link_id, info in meta.get("link_entries", {}).items():
        start = str(info.get("node1"))
        end = str(info.get("node2"))
        if start not in nodes or end not in nodes:
            continue
        length_m = max(_as_float(info.get("length_m"), 1.0), 0.1)
        diameter_m = max(_as_float(info.get("diameter_m"), 0.1), 0.01)
        state = snapshot.get("links", {}).get(link_id, {})
        flow_m3s = _as_float(state.get("flow_lps"), 0.0) / 1000.0
        headloss_m = abs(_as_float(state.get("headloss_m"), 0.0))
        tp_id = info.get("tp_id")
        wave_speed = wave_speed_by_tp_id.get(str(tp_id), default_wave_speed_mps)
        links[link_id] = TransientLink(
            id=link_id,
            start_node=start,
            end_node=end,
            length_m=length_m,
            diameter_m=diameter_m,
            friction_factor=_friction_factor(headloss_m, length_m, diameter_m, flow_m3s),
            wave_speed_mps=max(float(wave_speed), 1.0),
            initial_flow_m3s=flow_m3s,
            initial_head_start_m=_as_float(snapshot.get("nodes", {}).get(start, {}).get("head_m"), 0.0),
            initial_head_end_m=_as_float(snapshot.get("nodes", {}).get(end, {}).get("head_m"), 0.0),
            kind=str(info.get("kind", "pipe")),
            tp_id=tp_id,
            metadata=dict(info),
        )

    return TransientNetwork(
        nodes=nodes,
        links=links,
        metadata={
            "source": "epanet",
            "meta": meta,
            "snapshot_time_s": snapshot.get("time_s"),
        },
    )


def build_simple_network_from_request(
    request_data: Dict[str, Any],
    default_wave_speed_mps: float,
) -> TransientNetwork:
    """Fallback initializer for small tests and examples when EPANET is not requested."""
    normalized = _normalize_request_data(request_data)
    nodes: Dict[str, TransientNode] = {}
    links: Dict[str, TransientLink] = {}

    for src in normalized["sources"]:
        node_id = _node_id(src.get("conn_id_1", src.get("conn_code_1")))
        elev = _as_float(src.get("height"), 0.0)
        nodes[node_id] = TransientNode(
            id=node_id,
            elevation_m=elev,
            fixed_head_m=_pressure_pa_to_head_m(_as_float(src.get("p"), ATM_PRESSURE_PA), elev),
            tp_id=src.get("tp_id"),
            name=src.get("name"),
        )
    for sink in normalized["sinks"]:
        node_id = _node_id(sink.get("conn_id_1", sink.get("conn_code_1")))
        node = nodes.setdefault(node_id, TransientNode(id=node_id))
        node.demand_m3s += _flow_m3s_from_mass_kg_s(_as_float(sink.get("m"), 0.0))
        node.tp_id = sink.get("tp_id")
        node.name = sink.get("name")

    for idx, pipe in enumerate(normalized["pipes"]):
        c1 = pipe.get("conn_id_1", pipe.get("conn_code_1"))
        c2 = pipe.get("conn_id_2", pipe.get("conn_code_2"))
        n1 = _node_id(c1)
        n2 = _node_id(c2)
        nodes.setdefault(n1, TransientNode(id=n1, elevation_m=_as_float(pipe.get("tp_height_1"), 0.0)))
        nodes.setdefault(n2, TransientNode(id=n2, elevation_m=_as_float(pipe.get("tp_height_2"), 0.0)))
        tp_id = pipe.get("tp_id", pipe.get("tp_code", idx))
        link_id = f"P{int(tp_id)}_{idx}"
        q0 = 0.0
        h1 = nodes[n1].fixed_head_m if nodes[n1].fixed_head_m is not None else nodes[n1].elevation_m
        h2 = nodes[n2].fixed_head_m if nodes[n2].fixed_head_m is not None else nodes[n2].elevation_m
        links[link_id] = TransientLink(
            id=link_id,
            start_node=n1,
            end_node=n2,
            length_m=max(_as_float(pipe.get("length"), 1.0), 0.1),
            diameter_m=_diameter_m_from_pipe(pipe),
            roughness_m=_pipe_roughness_m(pipe),
            wave_speed_mps=max(float(default_wave_speed_mps), 1.0),
            initial_flow_m3s=q0,
            initial_head_start_m=h1,
            initial_head_end_m=h2,
            kind="pipe",
            tp_id=tp_id,
            name=pipe.get("name"),
        )

    return TransientNetwork(nodes=nodes, links=links, metadata={"source": "request_fallback"})
