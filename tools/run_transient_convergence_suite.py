from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List

import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from transient_solver.models import TransientLink, TransientNetwork, TransientNode
from transient_solver.solver import solve_transient


OUT = ROOT / "artifacts" / "transient_convergence"


def pump_trip_network() -> TransientNetwork:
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
                initial_flow_m3s=0.25,
                initial_head_start_m=100.0,
                initial_head_end_m=98.0,
                kind="pump",
                tp_id=1001,
            )
        },
    )


def read_rows(path: str) -> List[Dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def f(row: Dict[str, Any], key: str) -> float:
    value = row.get(key)
    if value in (None, ""):
        return 0.0
    return float(value)


def write_csv(path: Path, rows: Iterable[Dict[str, Any]], columns: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column) for column in columns})


def case_config(dt_s: float, rejoin_model: str) -> Dict[str, Any]:
    cavitation: Dict[str, Any] = {
        "model": "dvcm",
        "volume_tolerance_m3": 1.0e-10,
    }
    if rejoin_model == "joukowsky_limited":
        cavitation["rejoin"] = {
            "model": "joukowsky_limited",
            "coefficient": 1.0,
            "max_delta_head_m": 30.0,
            "time_weighted": False,
        }
    return {
        "duration_s": 5.0,
        "dt_s": dt_s,
        "cavitation": cavitation,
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
        "output": {
            "monitor_nodes": ["N2"],
            "monitor_links": ["L1"],
            "timeseries_interval_s": dt_s,
            "profile_links": [],
        },
    }


def run_case(dt_s: float, rejoin_model: str) -> Dict[str, Any]:
    name = f"pump_trip_{rejoin_model}_dt_{dt_s:g}".replace(".", "p")
    case_dir = OUT / name
    case_dir.mkdir(parents=True, exist_ok=True)
    result = solve_transient(pump_trip_network(), case_config(dt_s, rejoin_model), case_dir)
    node_rows = read_rows(result["files"]["node_timeseries_csv"])
    cavitation_rows = read_rows(result["files"]["cavitation_csv"])
    mass_rows = read_rows(result["files"]["mass_balance_csv"])
    cavity_by_time: Dict[float, float] = {}
    for row in cavitation_rows:
        time_s = f(row, "time_s")
        cavity_by_time[time_s] = cavity_by_time.get(time_s, 0.0) + f(row, "cavity_volume_m3")
    collapse_times = [
        f(row, "collapse_time_s")
        for row in cavitation_rows
        if str(row.get("phase")) in {"collapsed", "endpoint_collapsed", "node_collapsed"}
        and row.get("collapse_time_s") not in (None, "")
    ]
    metric = {
        "case": name,
        "rejoin_model": rejoin_model,
        "dt_s": dt_s,
        "steps": result["summary"]["steps"],
        "segment_count": result["summary"]["segment_count"],
        "min_pressure_pa": result["summary"]["min_pressure_pa"],
        "max_pressure_pa": result["summary"]["max_pressure_pa"],
        "min_pressure_bar_abs": result["summary"]["min_pressure_pa"] / 100000.0,
        "max_pressure_bar_abs": result["summary"]["max_pressure_pa"] / 100000.0,
        "max_cavity_volume_m3": result["cavitation_summary"]["max_cavity_volume_m3"],
        "collapse_count": result["cavitation_summary"]["collapse_count"],
        "first_collapse_time_s": min(collapse_times) if collapse_times else None,
        "last_collapse_time_s": max(collapse_times) if collapse_times else None,
        "max_rejoin_delta_head_m": result["cavitation_summary"]["max_rejoin_delta_head_m"],
        "rejoin_impulse_count": result["cavitation_summary"]["rejoin_impulse_count"],
        "limited_rejoin_count": result["cavitation_summary"]["limited_rejoin_count"],
        "max_global_residual_m3": result["mass_balance_summary"]["max_global_residual_m3"],
        "max_cavity_continuity_residual_m3": result["mass_balance_summary"][
            "max_cavity_continuity_residual_m3"
        ],
        "files": result["files"],
        "node_rows": node_rows,
        "cavity_by_time": cavity_by_time,
        "mass_rows": mass_rows,
    }
    return metric


def add_relative_errors(metrics: List[Dict[str, Any]]) -> None:
    by_model: Dict[str, Dict[str, Any]] = {}
    for metric in metrics:
        model = str(metric["rejoin_model"])
        if model not in by_model or metric["dt_s"] < by_model[model]["dt_s"]:
            by_model[model] = metric
    for metric in metrics:
        reference = by_model[str(metric["rejoin_model"])]
        metric["max_pressure_error_vs_fine_pa"] = metric["max_pressure_pa"] - reference["max_pressure_pa"]
        metric["min_pressure_error_vs_fine_pa"] = metric["min_pressure_pa"] - reference["min_pressure_pa"]
        metric["max_cavity_volume_error_vs_fine_m3"] = (
            metric["max_cavity_volume_m3"] - reference["max_cavity_volume_m3"]
        )
        metric["max_rejoin_delta_error_vs_fine_m"] = (
            metric["max_rejoin_delta_head_m"] - reference["max_rejoin_delta_head_m"]
        )


def plot_convergence(metrics: List[Dict[str, Any]]) -> Path:
    fig, axes = plt.subplots(2, 2, figsize=(11, 8))
    for model in sorted({str(metric["rejoin_model"]) for metric in metrics}):
        subset = sorted(
            [metric for metric in metrics if metric["rejoin_model"] == model],
            key=lambda item: item["dt_s"],
        )
        dt = [metric["dt_s"] for metric in subset]
        axes[0][0].plot(dt, [metric["max_pressure_bar_abs"] for metric in subset], marker="o", label=model)
        axes[0][1].plot(dt, [metric["max_cavity_volume_m3"] for metric in subset], marker="o", label=model)
        axes[1][0].plot(dt, [metric["max_rejoin_delta_head_m"] for metric in subset], marker="o", label=model)
        axes[1][1].plot(dt, [metric["max_global_residual_m3"] for metric in subset], marker="o", label=model)
    axes[0][0].set_ylabel("Max pressure (bar abs)")
    axes[0][1].set_ylabel("Max cavity volume (m3)")
    axes[1][0].set_ylabel("Max rejoin delta head (m)")
    axes[1][1].set_ylabel("Max global mass residual (m3)")
    for ax in axes.flat:
        ax.set_xlabel("Time step dt (s)")
        ax.set_xscale("log")
        ax.invert_xaxis()
        ax.grid(True, alpha=0.3)
        ax.legend()
    fig.suptitle("DVCM rejoining time-step convergence")
    fig.tight_layout()
    path = OUT / "dvcm_rejoin_convergence.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def plot_timeseries(metrics: List[Dict[str, Any]]) -> Path:
    finest_by_model: Dict[str, Dict[str, Any]] = {}
    for metric in metrics:
        model = str(metric["rejoin_model"])
        if model not in finest_by_model or metric["dt_s"] < finest_by_model[model]["dt_s"]:
            finest_by_model[model] = metric

    fig, axes = plt.subplots(3, 1, figsize=(11, 9), sharex=True)
    for model, metric in sorted(finest_by_model.items()):
        node = metric["node_rows"]
        mass = metric["mass_rows"]
        cavity_by_time = metric["cavity_by_time"]
        axes[0].plot([f(row, "time_s") for row in node], [f(row, "pressure_pa") / 100000.0 for row in node], label=model)
        axes[1].plot(sorted(cavity_by_time), [cavity_by_time[t] for t in sorted(cavity_by_time)], label=model)
        axes[2].plot([f(row, "time_s") for row in mass], [f(row, "global_residual_m3") for row in mass], label=model)
    axes[0].set_ylabel("N2 pressure (bar abs)")
    axes[1].set_ylabel("Cavity volume (m3)")
    axes[2].set_ylabel("Mass residual (m3)")
    axes[2].set_xlabel("Time (s)")
    for ax in axes:
        ax.grid(True, alpha=0.3)
        ax.legend()
    fig.suptitle("Finest-step DVCM rejoining behavior")
    fig.tight_layout()
    path = OUT / "dvcm_rejoin_timeseries.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def public_metric(metric: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: value
        for key, value in metric.items()
        if key not in {"files", "node_rows", "cavity_by_time", "mass_rows"}
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    metrics: List[Dict[str, Any]] = []
    for rejoin_model in ("blend", "joukowsky_limited"):
        for dt_s in (0.1, 0.05, 0.025):
            metrics.append(run_case(dt_s, rejoin_model))
    add_relative_errors(metrics)

    csv_path = OUT / "convergence_metrics.csv"
    columns = [
        "case",
        "rejoin_model",
        "dt_s",
        "steps",
        "segment_count",
        "min_pressure_bar_abs",
        "max_pressure_bar_abs",
        "max_cavity_volume_m3",
        "collapse_count",
        "first_collapse_time_s",
        "last_collapse_time_s",
        "max_rejoin_delta_head_m",
        "rejoin_impulse_count",
        "limited_rejoin_count",
        "max_global_residual_m3",
        "max_cavity_continuity_residual_m3",
        "max_pressure_error_vs_fine_pa",
        "min_pressure_error_vs_fine_pa",
        "max_cavity_volume_error_vs_fine_m3",
        "max_rejoin_delta_error_vs_fine_m",
    ]
    write_csv(csv_path, [public_metric(metric) for metric in metrics], columns)
    convergence_plot = plot_convergence(metrics)
    timeseries_plot = plot_timeseries(metrics)

    summary = {
        "description": "DVCM pump-trip rejoining convergence suite for commercial-solver-style regression.",
        "metrics_csv": str(csv_path),
        "plots": {
            "dvcm_rejoin_convergence": str(convergence_plot),
            "dvcm_rejoin_timeseries": str(timeseries_plot),
        },
        "cases": [public_metric(metric) for metric in metrics],
    }
    summary_path = OUT / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"summary": str(summary_path), "plots": summary["plots"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
