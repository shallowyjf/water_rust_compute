from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

from .initialization import build_network_from_epanet, build_simple_network_from_request
from .solver import solve_transient


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _as_float(value: Any, default: float) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _wave_speed_overrides(transient_cfg: Dict[str, Any]) -> Dict[str, float]:
    raw = (
        transient_cfg.get("wave_speed_by_tp_id")
        or transient_cfg.get("wave_speed_by_link")
        or transient_cfg.get("wave_speed_overrides")
        or {}
    )
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, float] = {}
    for key, value in raw.items():
        speed = _as_float(value, 0.0)
        if speed > 0.0:
            out[str(key)] = speed
    return out


def run_transient_pipeline(
    request_path: Path,
    response_path: Path,
    dll_path: Optional[Path],
    run_dir: Path,
    output_dir: Path,
) -> None:
    request_data = _load_json(request_path)
    calc_config = request_data.get("calculate_config", {})
    transient_cfg = calc_config.get("transient", {}) if isinstance(calc_config, dict) else {}
    if not isinstance(transient_cfg, dict):
        raise ValueError("calculate_config.transient must be an object")

    default_wave_speed = _as_float(transient_cfg.get("wave_speed_mps"), 1000.0)
    if default_wave_speed <= 0.0:
        raise ValueError("calculate_config.transient.wave_speed_mps must be > 0")
    initial_mode = str(transient_cfg.get("initial_mode", "epanet")).strip().lower()

    if initial_mode == "request":
        network = build_simple_network_from_request(request_data, default_wave_speed)
    else:
        if dll_path is None or not dll_path.exists():
            raise FileNotFoundError(f"EPANET DLL not found: {dll_path}")
        network = build_network_from_epanet(
            request_data=request_data,
            dll_path=dll_path,
            run_dir=run_dir,
            default_wave_speed_mps=default_wave_speed,
            wave_speed_by_tp_id=_wave_speed_overrides(transient_cfg),
        )

    report = solve_transient(network, transient_cfg, output_dir)
    response = {
        "calculate_id": str(request_data.get("calculate_id", "")),
        "code": 1,
        "message": None,
        "result": {
            "transient": report,
        },
    }
    _save_json(response_path, response)
