from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from transient_solver.models import ATM_PRESSURE_PA, GRAVITY, RHO_WATER, TransientLink, TransientNetwork, TransientNode
from transient_solver.solver import solve_transient


OUT = ROOT / "artifacts" / "transient_benchmarks"


def single_pipe(
    flow_m3s: float = 0.5,
    diameter_m: float = 1.0,
    kind: str = "pipe",
    friction_factor: float = 0.0,
    initial_head_end_m: float = 100.0,
) -> TransientNetwork:
    return TransientNetwork(
        nodes={
            "N1": TransientNode(id="N1", elevation_m=0.0, fixed_head_m=100.0),
            "N2": TransientNode(id="N2", elevation_m=0.0),
        },
        links={
            "L1": TransientLink(
                id="L1",
                start_node="N1",
                end_node="N2",
                length_m=1000.0,
                diameter_m=diameter_m,
                friction_factor=friction_factor,
                wave_speed_mps=1000.0,
                initial_flow_m3s=flow_m3s,
                initial_head_start_m=100.0,
                initial_head_end_m=initial_head_end_m,
                kind=kind,
                tp_id=1001,
            )
        },
    )


def two_pipe_junction() -> TransientNetwork:
    return TransientNetwork(
        nodes={
            "N1": TransientNode(id="N1", elevation_m=0.0, fixed_head_m=100.0),
            "J": TransientNode(id="J", elevation_m=0.0),
            "N2": TransientNode(id="N2", elevation_m=0.0),
        },
        links={
            "L1": TransientLink(
                id="L1",
                start_node="N1",
                end_node="J",
                length_m=500.0,
                diameter_m=0.5,
                friction_factor=0.01,
                wave_speed_mps=1000.0,
                initial_flow_m3s=0.25,
                initial_head_start_m=100.0,
                initial_head_end_m=99.0,
            ),
            "L2": TransientLink(
                id="L2",
                start_node="J",
                end_node="N2",
                length_m=500.0,
                diameter_m=0.5,
                friction_factor=0.01,
                wave_speed_mps=1000.0,
                initial_flow_m3s=0.25,
                initial_head_start_m=99.0,
                initial_head_end_m=98.0,
                kind="pump",
            ),
        },
    )


def run_case(name: str, network: TransientNetwork, cfg: Dict[str, Any]) -> Dict[str, Any]:
    case_dir = OUT / name
    case_dir.mkdir(parents=True, exist_ok=True)
    result = solve_transient(network, cfg, case_dir)
    return {
        "summary": result["summary"],
        "validation_summary": result["validation_summary"],
        "validation_metrics": result["validation_metrics"],
        "risk_summary": result["risk_summary"],
        "cavitation_summary": result.get("cavitation_summary", {}),
        "mass_balance_summary": result.get("mass_balance_summary", {}),
        "protection_summary": result.get("protection_summary", {}),
        "protection_envelopes": result.get("protection_envelopes", []),
        "engineering_checks": result["engineering_checks"],
        "files": result["files"],
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    cases: Dict[str, Any] = {}
    cases["instant_valve_joukowsky"] = run_case(
        "instant_valve_joukowsky",
        single_pipe(),
        {
            "duration_s": 0.2,
            "dt_s": 0.1,
            "events": [{"type": "valve_close", "target": "L1", "boundary": "end", "start_s": 0.0, "duration_s": 0.0}],
            "validation": {
                "cases": [
                    {
                        "type": "joukowsky_peak",
                        "node_id": "N2",
                        "initial_head_m": 100.0,
                        "initial_flow_m3s": 0.5,
                        "diameter_m": 1.0,
                        "wave_speed_mps": 1000.0,
                        "tolerance_pct": 1.0,
                    },
                    {
                        "type": "wave_arrival_time",
                        "expected_time_s": 0.1,
                        "tolerance_abs": 0.1,
                    },
                ]
            },
            "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1, "profile_links": []},
        },
    )
    cases["slow_valve_closure_pressure_bound"] = run_case(
        "slow_valve_closure_pressure_bound",
        single_pipe(flow_m3s=0.25, diameter_m=0.5),
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "events": [
                {
                    "type": "valve_close",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 2.0,
                    "opening_curve": {"mode": "linear", "initial_opening": 1.0, "final_opening": 0.0},
                    "loss_curve": {"mode": "default_gate_valve", "full_open_k": 0.2, "max_k": 1.0e8},
                }
            ],
            "validation": {
                "cases": [
                    {
                        "type": "pressure_bound",
                        "node_id": "N2",
                        "min_pressure_pa": 2339.0,
                        "max_pressure_pa": 6500000.0,
                    },
                    {
                        "type": "cavitation_clamp",
                        "node_id": "N2",
                        "vapor_pressure_pa": 2339.0,
                        "tolerance_abs": 1.0e-6,
                        "min_row_count": 1,
                    }
                ]
            },
            "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1, "profile_links": []},
        },
    )
    cases["pump_trip_dynamic_inertia"] = run_case(
        "pump_trip_dynamic_inertia",
        single_pipe(flow_m3s=0.25, diameter_m=0.5, kind="pump"),
        {
            "duration_s": 3.0,
            "dt_s": 0.05,
            "events": [
                {
                    "type": "pump_trip",
                    "target": "L1",
                    "start_s": 0.0,
                    "duration_s": 3.0,
                    "speed_curve": {
                        "mode": "dynamic_inertia",
                        "inertia_time_s": 1.0,
                        "initial_speed_ratio": 1.0,
                        "final_speed_ratio": 0.0,
                    },
                    "check_valve": {"mode": "reverse_flow_close"},
                }
            ],
            "validation": {
                "cases": [
                    {
                        "type": "flow_reduction",
                        "link_id": "L1",
                        "initial_flow_m3s": 0.25,
                        "max_final_flow_m3s": 0.2,
                    }
                ]
            },
            "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1, "profile_links": []},
        },
    )
    pressure_cap_pa = ATM_PRESSURE_PA + 250.0 * RHO_WATER * GRAVITY
    cases["relief_valve_pressure_cap"] = run_case(
        "relief_valve_pressure_cap",
        single_pipe(flow_m3s=0.25, diameter_m=0.5),
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "events": [
                {
                    "type": "valve_close",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 2.0,
                    "opening_curve": {"mode": "linear", "initial_opening": 1.0, "final_opening": 0.0},
                    "loss_curve": {"mode": "default_gate_valve"},
                }
            ],
            "protection_devices": [
                {
                    "type": "relief_valve",
                    "node_id": "N2",
                    "set_head_m": 250.0,
                    "conductance_m3s_per_sqrt_m": 0.2,
                    "max_flow_m3s": 2.0,
                }
            ],
            "validation": {
                "cases": [
                    {
                        "type": "pressure_bound",
                        "node_id": "N2",
                        "max_pressure_pa": pressure_cap_pa + 1.0e-6,
                    },
                    {"type": "protection_activation", "min_active_count": 1},
                ]
            },
            "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1, "profile_links": []},
        },
    )
    cases["air_valve_vacuum_limit"] = run_case(
        "air_valve_vacuum_limit",
        single_pipe(flow_m3s=0.25, diameter_m=0.5),
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "cavitation": {"model": "none"},
            "events": [
                {
                    "type": "valve_close",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 2.0,
                    "opening_curve": {"mode": "linear", "initial_opening": 1.0, "final_opening": 0.0},
                    "loss_curve": {"mode": "default_gate_valve"},
                }
            ],
            "protection_devices": [
                {
                    "type": "air_valve",
                    "node_id": "N2",
                    "open_head_m": 0.0,
                    "conductance_m3s_per_sqrt_m": 0.2,
                    "max_flow_m3s": 2.0,
                }
            ],
            "validation": {
                "cases": [
                    {
                        "type": "pressure_bound",
                        "node_id": "N2",
                        "min_pressure_pa": ATM_PRESSURE_PA - 1.0e-6,
                    },
                    {"type": "protection_activation", "min_active_count": 1},
                ]
            },
            "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1, "profile_links": []},
        },
    )
    cases["pump_trip_dvcm_lifecycle"] = run_case(
        "pump_trip_dvcm_lifecycle",
        single_pipe(
            flow_m3s=0.25,
            diameter_m=0.5,
            kind="pump",
            friction_factor=0.01,
            initial_head_end_m=98.0,
        ),
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "cavitation": {"model": "dvcm", "volume_tolerance_m3": 1.0e-10},
            "events": [
                {
                    "type": "pump_trip",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 1.0,
                    "speed_curve": {
                        "mode": "linear",
                        "initial_speed_ratio": 1.0,
                        "final_speed_ratio": 0.0,
                    },
                }
            ],
            "validation": {
                "cases": [
                    {
                        "type": "cavitation_lifecycle",
                        "min_formed_count": 1,
                        "min_collapse_count": 1,
                        "min_max_cavity_volume_m3": 1.0e-6,
                    },
                    {
                        "type": "mass_balance",
                        "max_global_residual_m3": 0.01,
                        "max_junction_residual_m3s": 1.0e-9,
                        "max_cavity_continuity_residual_m3": 1.0e-12,
                    },
                ]
            },
            "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.05, "profile_links": []},
        },
    )
    cases["pump_trip_dvcm_rejoin_limited"] = run_case(
        "pump_trip_dvcm_rejoin_limited",
        single_pipe(
            flow_m3s=0.25,
            diameter_m=0.5,
            kind="pump",
            friction_factor=0.01,
            initial_head_end_m=98.0,
        ),
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "cavitation": {
                "model": "dvcm",
                "volume_tolerance_m3": 1.0e-10,
                "rejoin": {
                    "model": "joukowsky_limited",
                    "coefficient": 1.0,
                    "max_delta_head_m": 30.0,
                    "time_weighted": False,
                },
            },
            "events": [
                {
                    "type": "pump_trip",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 1.0,
                    "speed_curve": {
                        "mode": "linear",
                        "initial_speed_ratio": 1.0,
                        "final_speed_ratio": 0.0,
                    },
                }
            ],
            "validation": {
                "cases": [
                    {
                        "type": "cavitation_lifecycle",
                        "min_formed_count": 1,
                        "min_collapse_count": 1,
                        "min_max_cavity_volume_m3": 1.0e-6,
                    },
                    {
                        "type": "rejoin_pressure_bound",
                        "min_rejoin_event_count": 1,
                        "min_rejoin_impulse_count": 1,
                        "min_rejoin_delta_head_m": 1.0e-6,
                        "max_rejoin_delta_head_m": 30.0 + 1.0e-9,
                    },
                    {
                        "type": "mass_balance",
                        "max_global_residual_m3": 0.01,
                        "max_junction_residual_m3s": 1.0e-9,
                        "max_cavity_continuity_residual_m3": 1.0e-12,
                    },
                ]
            },
            "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.05, "profile_links": []},
        },
    )
    cases["junction_dvcm_lifecycle"] = run_case(
        "junction_dvcm_lifecycle",
        two_pipe_junction(),
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "cavitation": {"model": "dvcm"},
            "events": [
                {
                    "type": "pump_trip",
                    "target": "L2",
                    "start_s": 0.5,
                    "duration_s": 1.0,
                    "speed_curve": {
                        "mode": "linear",
                        "initial_speed_ratio": 1.0,
                        "final_speed_ratio": 0.0,
                    },
                }
            ],
            "validation": {
                "cases": [
                    {
                        "type": "cavitation_lifecycle",
                        "min_formed_count": 2,
                        "min_collapse_count": 2,
                        "min_endpoint_formed_count": 1,
                        "min_node_formed_count": 1,
                        "min_node_collapse_count": 1,
                    },
                    {
                        "type": "mass_balance",
                        "max_global_residual_m3": 0.005,
                        "max_junction_residual_m3s": 1.0e-9,
                        "max_cavity_continuity_residual_m3": 1.0e-12,
                    },
                ]
            },
            "output": {
                "monitor_nodes": ["J", "N2"],
                "monitor_links": ["L1", "L2"],
                "timeseries_interval_s": 0.05,
                "profile_links": [],
            },
        },
    )
    summary = {
        "cases": cases,
        "totals": {
            "case_count": len(cases),
            "validation_total": sum(case["validation_summary"]["total"] for case in cases.values()),
            "validation_failed": sum(case["validation_summary"]["failed"] for case in cases.values()),
        },
    }
    out_path = OUT / "benchmarks.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"benchmarks": str(out_path), "totals": summary["totals"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
