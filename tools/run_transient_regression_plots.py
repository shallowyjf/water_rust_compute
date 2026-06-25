from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from transient_solver.models import TransientLink, TransientNetwork, TransientNode
from transient_solver.solver import solve_transient


OUT = ROOT / "artifacts" / "transient_regression"


def network(kind: str = "pipe", flow_m3s: float = 0.25) -> TransientNetwork:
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
                diameter_m=0.5,
                friction_factor=0.01,
                wave_speed_mps=1000.0,
                initial_flow_m3s=flow_m3s,
                initial_head_start_m=100.0,
                initial_head_end_m=98.0,
                kind=kind,
                tp_id=1001,
            )
        },
    )


def junction_network() -> TransientNetwork:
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


def rows(path: str) -> List[Dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def f(row: Dict[str, Any], key: str) -> float:
    value = row.get(key)
    if value in (None, ""):
        return 0.0
    return float(value)


def run_case(
    name: str,
    kind: str,
    cfg: Dict[str, Any],
    network_override: TransientNetwork | None = None,
) -> Dict[str, Any]:
    case_dir = OUT / name
    case_dir.mkdir(parents=True, exist_ok=True)
    result = solve_transient(network_override or network(kind=kind), cfg, case_dir)
    result["case_dir"] = str(case_dir)
    return result


def plot_valves(results: Dict[str, Dict[str, Any]]) -> Path:
    fig, axes = plt.subplots(2, 1, figsize=(10, 7), sharex=True)
    for label, result in results.items():
        node = rows(result["files"]["node_timeseries_csv"])
        dev = rows(result["files"]["device_timeseries_csv"])
        axes[0].plot([f(r, "time_s") for r in node], [f(r, "pressure_pa") / 100000.0 for r in node], label=label)
        axes[1].plot([f(r, "time_s") for r in dev], [f(r, "conductance_factor") for r in dev], label=label)
    axes[0].set_ylabel("N2 pressure (bar abs)")
    axes[0].grid(True, alpha=0.3)
    axes[0].legend()
    axes[1].set_ylabel("Valve conductance factor")
    axes[1].set_xlabel("Time (s)")
    axes[1].grid(True, alpha=0.3)
    fig.suptitle("Valve closure model comparison")
    fig.tight_layout()
    path = OUT / "valve_closure_comparison.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def plot_pumps(results: Dict[str, Dict[str, Any]]) -> Path:
    fig, axes = plt.subplots(3, 1, figsize=(10, 9), sharex=True)
    for label, result in results.items():
        link = rows(result["files"]["link_timeseries_csv"])
        dev = rows(result["files"]["device_timeseries_csv"])
        axes[0].plot([f(r, "time_s") for r in dev], [f(r, "speed_ratio") for r in dev], label=label)
        axes[1].plot([f(r, "time_s") for r in link], [f(r, "flow_m3s") for r in link], label=label)
        axes[2].plot([f(r, "time_s") for r in link], [f(r, "pressure_end_pa") / 100000.0 for r in link], label=label)
    axes[0].set_ylabel("Speed ratio")
    axes[1].set_ylabel("Flow (m3/s)")
    axes[2].set_ylabel("N2 pressure (bar abs)")
    axes[2].set_xlabel("Time (s)")
    for ax in axes:
        ax.grid(True, alpha=0.3)
        ax.legend()
    fig.suptitle("Pump start and trip scenarios")
    fig.tight_layout()
    path = OUT / "pump_operation_comparison.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def plot_protection(results: Dict[str, Dict[str, Any]]) -> Path:
    fig, axes = plt.subplots(2, 1, figsize=(10, 7), sharex=True)
    for label, result in results.items():
        node = rows(result["files"]["node_timeseries_csv"])
        axes[0].plot([f(r, "time_s") for r in node], [f(r, "pressure_pa") / 100000.0 for r in node], label=label)
        protection_path = result["files"].get("protection_timeseries_csv")
        if protection_path:
            prot = rows(protection_path)
            axes[1].plot([f(r, "time_s") for r in prot], [f(r, "flow_leave_m3s") for r in prot], label=label)
    axes[0].set_ylabel("N2 pressure (bar abs)")
    axes[1].set_ylabel("Protection flow (m3/s)")
    axes[1].set_xlabel("Time (s)")
    for ax in axes:
        ax.grid(True, alpha=0.3)
        ax.legend()
    fig.suptitle("Protection device effects")
    fig.tight_layout()
    path = OUT / "protection_device_effects.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def plot_cavitation_models(results: Dict[str, Dict[str, Any]]) -> Path:
    fig, axes = plt.subplots(3, 1, figsize=(10, 9), sharex=True)
    for label, result in results.items():
        node = rows(result["files"]["node_timeseries_csv"])
        axes[0].plot([f(r, "time_s") for r in node], [f(r, "pressure_pa") / 100000.0 for r in node], label=label)

        cavity_by_time: Dict[float, float] = {}
        for row in rows(result["files"]["cavitation_csv"]):
            time_s = f(row, "time_s")
            volume = f(row, "cavity_volume_m3") or f(row, "approx_cavity_volume_m3")
            cavity_by_time[time_s] = cavity_by_time.get(time_s, 0.0) + volume
        axes[1].plot(sorted(cavity_by_time), [cavity_by_time[t] for t in sorted(cavity_by_time)], label=label)

        mass = rows(result["files"]["mass_balance_csv"])
        axes[2].plot(
            [f(r, "time_s") for r in mass],
            [f(r, "global_residual_m3") for r in mass],
            label=label,
        )
    axes[0].set_ylabel("N2 pressure (bar abs)")
    axes[1].set_ylabel("Cavity volume (m3)")
    axes[2].set_ylabel("Mass residual (m3)")
    axes[2].set_xlabel("Time (s)")
    for ax in axes:
        ax.grid(True, alpha=0.3)
        ax.legend()
    fig.suptitle("Pressure clamp and DVCM comparison")
    fig.tight_layout()
    path = OUT / "cavitation_model_comparison.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def plot_cavity_locations(result: Dict[str, Any]) -> Path:
    totals: Dict[str, Dict[float, float]] = {"interior": {}, "endpoint": {}, "junction": {}}
    for row in rows(result["files"]["cavitation_csv"]):
        location = str(row.get("location_type") or "interior")
        if location not in totals:
            continue
        time_s = f(row, "time_s")
        volume = f(row, "cavity_volume_m3")
        totals[location][time_s] = totals[location].get(time_s, 0.0) + volume
    fig, ax = plt.subplots(figsize=(10, 5))
    for location, values in totals.items():
        ax.plot(sorted(values), [values[t] for t in sorted(values)], label=location)
    ax.set_xlabel("Time (s)")
    ax.set_ylabel("Cavity volume (m3)")
    ax.grid(True, alpha=0.3)
    ax.legend()
    fig.suptitle("DVCM cavity lifecycle by location")
    fig.tight_layout()
    path = OUT / "dvcm_location_lifecycle.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def plot_risk_summary(results: Dict[str, Dict[str, Any]]) -> Path:
    names = list(results.keys())
    min_bar = [result["summary"]["min_pressure_pa"] / 100000.0 for result in results.values()]
    max_bar = [result["summary"]["max_pressure_pa"] / 100000.0 for result in results.values()]
    fig, ax = plt.subplots(figsize=(10, 5))
    x = range(len(names))
    ax.bar([i - 0.18 for i in x], min_bar, width=0.36, label="Min pressure")
    ax.bar([i + 0.18 for i in x], max_bar, width=0.36, label="Max pressure")
    ax.set_xticks(list(x))
    ax.set_xticklabels(names, rotation=20, ha="right")
    ax.set_ylabel("Pressure (bar abs)")
    ax.grid(True, axis="y", alpha=0.3)
    ax.legend()
    fig.suptitle("Scenario pressure envelope summary")
    fig.tight_layout()
    path = OUT / "scenario_pressure_summary.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    cases: Dict[str, Dict[str, Any]] = {}
    base_output = {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.05, "profile_links": []}
    cases["valve_linear"] = run_case(
        "valve_linear",
        "pipe",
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
            "output": base_output,
        },
    )
    cases["valve_equal_percentage"] = run_case(
        "valve_equal_percentage",
        "pipe",
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "events": [
                {
                    "type": "valve_close",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 2.0,
                    "opening_curve": {
                        "mode": "equal_percentage",
                        "initial_opening": 1.0,
                        "final_opening": 0.0,
                        "rangeability": 50.0,
                    },
                    "loss_curve": {"mode": "default_gate_valve"},
                }
            ],
            "output": base_output,
        },
    )
    cases["pump_trip_inertia"] = run_case(
        "pump_trip_inertia",
        "pump",
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "events": [
                {
                    "type": "pump_trip",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 3.0,
                    "speed_curve": {
                        "mode": "exponential_decay",
                        "inertia_time_s": 1.0,
                        "initial_speed_ratio": 1.0,
                        "final_speed_ratio": 0.0,
                    },
                    "pump_curve": {
                        "points": [
                            {"flow_m3s": 0.0, "head_m": 45.0},
                            {"flow_m3s": 0.25, "head_m": 35.0},
                            {"flow_m3s": 0.5, "head_m": 5.0},
                        ]
                    },
                    "check_valve": {"mode": "reverse_flow_close"},
                }
            ],
            "output": base_output,
        },
    )
    cases["pump_start_ramp"] = run_case(
        "pump_start_ramp",
        "pump",
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "events": [
                {
                    "type": "pump_start",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 3.0,
                    "speed_curve": {"mode": "linear", "initial_speed_ratio": 0.0, "final_speed_ratio": 1.0},
                    "pump_curve": {
                        "points": [
                            {"flow_m3s": 0.0, "head_m": 45.0},
                            {"flow_m3s": 0.25, "head_m": 35.0},
                            {"flow_m3s": 0.5, "head_m": 5.0},
                        ]
                    },
                }
            ],
            "output": base_output,
        },
    )
    cases["relief_valve_cap"] = run_case(
        "relief_valve_cap",
        "pipe",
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
            "output": base_output,
        },
    )
    cases["air_valve_floor"] = run_case(
        "air_valve_floor",
        "pipe",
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
            "output": base_output,
        },
    )
    cases["surge_tank_trip"] = run_case(
        "surge_tank_trip",
        "pump",
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "events": [
                {
                    "type": "pump_trip",
                    "target": "L1",
                    "start_s": 0.5,
                    "duration_s": 3.0,
                    "speed_curve": {
                        "mode": "exponential_decay",
                        "inertia_time_s": 1.0,
                        "initial_speed_ratio": 1.0,
                        "final_speed_ratio": 0.0,
                    },
                    "pump_curve": {
                        "points": [
                            {"flow_m3s": 0.0, "head_m": 45.0},
                            {"flow_m3s": 0.25, "head_m": 35.0},
                            {"flow_m3s": 0.5, "head_m": 5.0},
                        ]
                    },
                    "check_valve": {"mode": "reverse_flow_close"},
                }
            ],
            "protection_devices": [
                {
                    "type": "surge_tank",
                    "node_id": "N2",
                    "initial_head_m": 98.0,
                    "tank_area_m2": 20.0,
                    "conductance_m3s_per_sqrt_m": 0.2,
                    "max_flow_m3s": 1.0,
                }
            ],
            "output": base_output,
        },
    )
    short_trip_event = [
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
    ]
    cases["pump_trip_pressure_clamp"] = run_case(
        "pump_trip_pressure_clamp",
        "pump",
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "cavitation": {"model": "pressure_clamp"},
            "events": short_trip_event,
            "output": base_output,
        },
    )
    cases["pump_trip_dvcm"] = run_case(
        "pump_trip_dvcm",
        "pump",
        {
            "duration_s": 5.0,
            "dt_s": 0.05,
            "cavitation": {"model": "dvcm", "volume_tolerance_m3": 1.0e-10},
            "events": short_trip_event,
            "output": base_output,
        },
    )
    cases["junction_dvcm"] = run_case(
        "junction_dvcm",
        "pump",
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
            "output": {
                "monitor_nodes": ["J", "N2"],
                "monitor_links": ["L1", "L2"],
                "timeseries_interval_s": 0.05,
                "profile_links": [],
            },
        },
        network_override=junction_network(),
    )

    valve_plot = plot_valves(
        {
            "linear": cases["valve_linear"],
            "equal percentage": cases["valve_equal_percentage"],
        }
    )
    pump_plot = plot_pumps(
        {
            "trip inertia": cases["pump_trip_inertia"],
            "start ramp": cases["pump_start_ramp"],
        }
    )
    protection_plot = plot_protection(
        {
            "base valve": cases["valve_linear"],
            "relief cap": cases["relief_valve_cap"],
            "air valve": cases["air_valve_floor"],
            "surge tank": cases["surge_tank_trip"],
        }
    )
    cavitation_plot = plot_cavitation_models(
        {
            "pressure clamp": cases["pump_trip_pressure_clamp"],
            "DVCM": cases["pump_trip_dvcm"],
        }
    )
    location_plot = plot_cavity_locations(cases["junction_dvcm"])
    summary_plot = plot_risk_summary(cases)
    summary = {
        "plots": {
            "valve_closure_comparison": str(valve_plot),
            "pump_operation_comparison": str(pump_plot),
            "protection_device_effects": str(protection_plot),
            "cavitation_model_comparison": str(cavitation_plot),
            "dvcm_location_lifecycle": str(location_plot),
            "scenario_pressure_summary": str(summary_plot),
        },
        "cases": {
            name: {
                "summary": result["summary"],
                "risk_summary": result["risk_summary"],
                "protection_summary": result.get("protection_summary", {}),
                "cavitation_summary": result.get("cavitation_summary", {}),
                "mass_balance_summary": result.get("mass_balance_summary", {}),
                "engineering_checks": result["engineering_checks"],
                "files": result["files"],
            }
            for name, result in cases.items()
        },
    }
    summary_path = OUT / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"summary": str(summary_path), "plots": summary["plots"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
