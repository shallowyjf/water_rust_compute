import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import wntr
from wntr.epanet.msx.io import MsxBinFile
from wntr.epanet.msx.toolkit import MSXepanet

import epanet_adapter


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: Dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _extract_request_from_response(base_response: Dict[str, Any]) -> Dict[str, Any]:
    if "calculate_param" in base_response and isinstance(base_response.get("calculate_param"), dict):
        return base_response
    if "payload" in base_response and isinstance(base_response.get("payload"), dict):
        payload = base_response.get("payload", {})
        if isinstance(payload.get("calculate_param"), dict):
            return base_response

    candidate_keys = ("request_data", "request", "origin_request")
    for key in candidate_keys:
        candidate = base_response.get(key)
        if not isinstance(candidate, dict):
            continue
        if "calculate_param" in candidate and isinstance(candidate.get("calculate_param"), dict):
            return candidate
        if "payload" in candidate and isinstance(candidate.get("payload"), dict):
            payload = candidate.get("payload", {})
            if isinstance(payload.get("calculate_param"), dict):
                return candidate

    raise ValueError(
        "request data not found in response json; expected one of: "
        "response.calculate_param, response.payload.calculate_param, "
        "response.request_data.calculate_param, response.request.calculate_param, "
        "response.origin_request.calculate_param"
    )


def _extract_hyd_file_from_response(base_response: Dict[str, Any], base_dir: Path) -> Optional[Path]:
    candidates: List[Any] = []
    candidates.extend(
        [
            base_response.get("hyd_file"),
            base_response.get("hydraulic_file"),
            base_response.get("hydraulics_file"),
            base_response.get("hydraulic_result_file"),
        ]
    )
    result = base_response.get("result")
    if isinstance(result, dict):
        candidates.extend(
            [
                result.get("hyd_file"),
                result.get("hydraulic_file"),
                result.get("hydraulics_file"),
                result.get("hydraulic_result_file"),
            ]
        )
        hydraulic = result.get("hydraulic")
        if isinstance(hydraulic, dict):
            candidates.extend(
                [
                    hydraulic.get("hyd_file"),
                    hydraulic.get("hydraulic_file"),
                    hydraulic.get("hydraulics_file"),
                    hydraulic.get("hydraulic_result_file"),
                    hydraulic.get("file"),
                    hydraulic.get("path"),
                ]
            )

    for raw in candidates:
        if not raw:
            continue
        p = Path(str(raw))
        if not p.is_absolute():
            p = (base_dir / p).resolve()
        else:
            p = p.resolve()
        if p.exists():
            return p
    return None


def _to_int(value: Any, default: int) -> int:
    try:
        v = int(float(value))
        return v
    except Exception:
        return default


def _guess_step_seconds(raw: Any, default_seconds: int = 3600) -> int:
    if raw is None:
        return default_seconds
    try:
        v = float(raw)
    except Exception:
        return default_seconds
    if v <= 0:
        return default_seconds
    # Compatibility rule:
    # - small values are interpreted as hours (e.g. 0.3 -> 1080 s, 1 -> 3600 s)
    # - larger values are interpreted as seconds
    if v <= 6:
        return max(int(round(v * 3600.0)), 1)
    return max(int(round(v)), 1)


def _build_msx_compatible_text(msx_text: str) -> str:
    lines = msx_text.splitlines()
    out: List[str] = []
    section = ""
    tank_block: List[str] = []
    saw_tank_reaction = False

    def flush_tank_block() -> None:
        nonlocal saw_tank_reaction
        if not tank_block:
            return
        if not saw_tank_reaction:
            out.append("FORMULA     CRAVG   0")
            out.append("FORMULA     CRMAX   0")
            out.append("RATE        MLOSS   0")
            out.append("FORMULA     MTOT    0")
        out.extend(tank_block)
        tank_block.clear()
        saw_tank_reaction = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if section == "TANK":
                flush_tank_block()
            section = stripped.strip("[]").upper()
            out.append(line)
            continue

        if section == "SPECIES":
            token = line.lstrip().split(" ", 1)[0].upper() if line.lstrip() else ""
            if token == "WALL":
                left_ws = line[: len(line) - len(line.lstrip())]
                rest = line.lstrip()[4:]
                out.append(f"{left_ws}BULK{rest}")
                continue
            out.append(line)
            continue

        if section == "TANK":
            if stripped and not stripped.startswith(";"):
                key = stripped.split()[0].upper()
                if key in {"FORMULA", "RATE"}:
                    saw_tank_reaction = True
            tank_block.append(line)
            continue

        out.append(line)

    if section == "TANK":
        flush_tank_block()

    return "\n".join(out) + "\n"


def _run_msx(
    model_inp: Path,
    msx_src: Path,
    run_dir: Path,
    hyd_step_seconds: int,
    simulate_steps: int,
    prefix: str,
    hyd_file: Optional[Path] = None,
) -> Tuple[Path, Path, Path, str]:
    wn = wntr.network.WaterNetworkModel(str(model_inp))
    wn.options.time.hydraulic_timestep = hyd_step_seconds
    wn.options.time.quality_timestep = hyd_step_seconds
    wn.options.time.report_timestep = hyd_step_seconds
    wn.options.time.duration = hyd_step_seconds * max(simulate_steps, 1)

    msx_inp = run_dir / f"{prefix}-msx.inp"
    wntr.network.io.write_inpfile(wn, str(msx_inp))

    msx_compat = run_dir / f"{prefix}-msx-rust-compat.msx"
    msx_compat.write_text(_build_msx_compatible_text(msx_src.read_text(encoding="utf-8")), encoding="utf-8")

    msx_rpt = run_dir / f"{prefix}-msx.rpt"
    msx_out = run_dir / f"{prefix}-msx.out"
    msx_bin = run_dir / f"{prefix}-msx.msxbin"

    msx = MSXepanet(str(msx_inp), str(msx_rpt), str(msx_out), str(msx_compat))
    msx.ENopen(str(msx_inp), str(msx_rpt), str(msx_out))
    try:
        msx.MSXopen(str(msx_compat))
        hyd_mode = "recomputed"
        if hyd_file is not None:
            msx.MSXusehydfile(str(hyd_file))
            hyd_mode = "response_hyd_file"
        else:
            msx.MSXsolveH()
        msx.MSXinit(1)
        msx.MSXsolveQ()
        msx.MSXsaveoutfile(str(msx_bin))
        msx.MSXreport()
        msx.MSXclose()
    finally:
        msx.ENclose()

    return msx_inp, msx_bin, msx_rpt, hyd_mode


def _extract_and_export_msx(
    msx_inp: Path,
    msx_bin: Path,
    output_dir: Path,
    prefix: str,
    link_entries: Dict[str, Any],
) -> Dict[str, Any]:
    wn = wntr.network.WaterNetworkModel(str(msx_inp))
    res = MsxBinFile(str(msx_bin), wn)
    species = list(res.link.keys())
    if not species:
        raise RuntimeError("MSX output has no species.")

    node_csv: Dict[str, str] = {}
    link_csv: Dict[str, str] = {}
    for sp in species:
        node_df = res.node[sp].copy()
        node_df.index.name = "time_s"
        node_path = output_dir / f"{prefix}-rust-node-{sp}.csv"
        node_df.to_csv(node_path, encoding="utf-8")
        node_csv[sp] = str(node_path)

        link_df = res.link[sp].copy()
        link_df.index.name = "time_s"
        link_path = output_dir / f"{prefix}-rust-link-{sp}.csv"
        link_df.to_csv(link_path, encoding="utf-8")
        link_csv[sp] = str(link_path)

    link_map_rows: List[Dict[str, Any]] = []
    for link_id, info in link_entries.items():
        link_map_rows.append(
            {
                "link_id": link_id,
                "tp_id": info.get("tp_id"),
                "kind": info.get("kind"),
                "node1": info.get("node1"),
                "node2": info.get("node2"),
            }
        )
    link_map_path = output_dir / f"{prefix}-rust-link-id-map.csv"
    pd.DataFrame(link_map_rows).to_csv(link_map_path, index=False, encoding="utf-8")

    sp0 = species[0]
    time_index = list(res.link[sp0].index)
    summary = {
        "species": species,
        "time_steps": int(len(time_index)),
        "max_time_s": int(max(time_index)) if time_index else 0,
        "node_count": int(res.node[sp0].shape[1]),
        "link_count": int(res.link[sp0].shape[1]),
        "node_csv": node_csv,
        "link_csv": link_csv,
        "link_id_map_csv": str(link_map_path),
    }

    last_row_by_species: Dict[str, Dict[str, float]] = {}
    for sp in species:
        last_row_by_species[sp] = res.link[sp].iloc[-1].astype(float).to_dict()

    pipe_rust: List[Dict[str, Any]] = []
    for link_id, info in link_entries.items():
        item = {"link_id": link_id, "tp_id": info.get("tp_id"), "kind": info.get("kind")}
        for sp in species:
            item[sp] = float(last_row_by_species[sp].get(link_id, 0.0))
        pipe_rust.append(item)

    return {"summary": summary, "pipe_rust": pipe_rust}


def _merge_rust_into_pipe_objects(result: Dict[str, Any], pipe_rust: List[Dict[str, Any]], species: List[str]) -> None:
    pipes = result.get("pipes")
    if not isinstance(pipes, list):
        return

    # Use queue-by-tp_id to handle potential duplicate tp_id values safely.
    rust_by_tp_id: Dict[str, List[Dict[str, Any]]] = {}
    for item in pipe_rust:
        tp_id = item.get("tp_id")
        if tp_id is None:
            continue
        key = str(tp_id)
        rust_by_tp_id.setdefault(key, []).append(item)

    for pipe in pipes:
        tp_id = pipe.get("tp_id")
        if tp_id is None:
            continue
        key = str(tp_id)
        q = rust_by_tp_id.get(key)
        if not q:
            continue
        rust_item = q.pop(0)
        for sp in species:
            if sp in rust_item:
                pipe[sp] = float(rust_item[sp])


def run_rust_pipeline(
    request_path: Path,
    response_path: Path,
    dll_path: Path,
    msx_path: Path,
    run_dir: Path,
    output_dir: Path,
    hyd_step_seconds_override: Optional[int] = None,
    simulate_steps_override: Optional[int] = None,
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    base_response_path = output_dir / f"{request_path.stem}-response-epanet-base.json"
    epanet_adapter.run_pipeline(request_path, base_response_path, dll_path, run_dir)

    req = _load_json(request_path)
    base_response = _load_json(base_response_path)
    meta = _load_json(run_dir / "meta.json")
    calc_id = str(req.get("calculate_id", request_path.stem))
    calc_cfg = req.get("calculate_config", {})

    hyd_step_seconds = hyd_step_seconds_override
    if hyd_step_seconds is None:
        hyd_step_seconds = _guess_step_seconds(calc_cfg.get("hydraulic_time_step"), 3600)
    simulate_steps = simulate_steps_override
    if simulate_steps is None:
        simulate_steps = _to_int(calc_cfg.get("hydraulic_simulate_steps"), 24)
    simulate_steps = max(simulate_steps, 1)

    msx_inp, msx_bin, msx_rpt, hyd_mode = _run_msx(
        model_inp=run_dir / "model.inp",
        msx_src=msx_path,
        run_dir=run_dir,
        hyd_step_seconds=hyd_step_seconds,
        simulate_steps=simulate_steps,
        prefix=calc_id,
    )

    rust_data = _extract_and_export_msx(
        msx_inp=msx_inp,
        msx_bin=msx_bin,
        output_dir=output_dir,
        prefix=calc_id,
        link_entries=meta.get("link_entries", {}),
    )

    rust_summary = {
        "enabled": True,
        "model": "iron_rust_bernats2012",
        "msx_file": str(msx_path),
        "msx_rpt": str(msx_rpt),
        "msx_bin": str(msx_bin),
        "hydraulic_time_step_s": hyd_step_seconds,
        "simulate_steps": simulate_steps,
        "hydraulic_mode": hyd_mode,
        **rust_data["summary"],
    }
    rust_summary_path = output_dir / f"{calc_id}-rust-summary.json"
    _save_json(rust_summary_path, rust_summary)

    result = base_response.setdefault("result", {})
    result["rust_msx"] = rust_summary
    result["rust_msx"]["summary_file"] = str(rust_summary_path)
    # Keep output shape close to original response: enrich existing pipes only.
    if "pipe_rust" in result:
        del result["pipe_rust"]
    _merge_rust_into_pipe_objects(result, rust_data["pipe_rust"], rust_summary["species"])

    _save_json(response_path, base_response)


def run_rust_pipeline_from_response(
    request_path: Optional[Path],
    response_in_path: Path,
    response_path: Path,
    msx_path: Path,
    run_dir: Path,
    output_dir: Path,
    hyd_step_seconds_override: Optional[int] = None,
    simulate_steps_override: Optional[int] = None,
    require_response_hydraulics: bool = False,
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    base_response = _load_json(response_in_path)
    if request_path is None:
        req = _extract_request_from_response(base_response)
    else:
        req = _load_json(request_path)
    hyd_file = _extract_hyd_file_from_response(base_response, response_in_path.parent.resolve())
    if require_response_hydraulics and hyd_file is None:
        raise ValueError(
            "response hyd file not found; provide hyd file path in response "
            "(hyd_file/hydraulic_file or result.hydraulic.path)"
        )
    epanet_adapter.build_epanet_input(req, run_dir / "model.inp", run_dir / "meta.json")
    meta = _load_json(run_dir / "meta.json")
    calc_id = str(
        req.get("calculate_id")
        or base_response.get("calculate_id")
        or (request_path.stem if request_path is not None else response_in_path.stem)
    )

    # Direct-from-response mode defaults to a 1-hour MSX run.
    hyd_step_seconds = hyd_step_seconds_override if hyd_step_seconds_override is not None else 3600
    simulate_steps = simulate_steps_override if simulate_steps_override is not None else 1
    hyd_step_seconds = max(int(hyd_step_seconds), 1)
    simulate_steps = max(int(simulate_steps), 1)

    msx_inp, msx_bin, msx_rpt, hyd_mode = _run_msx(
        model_inp=run_dir / "model.inp",
        msx_src=msx_path,
        run_dir=run_dir,
        hyd_step_seconds=hyd_step_seconds,
        simulate_steps=simulate_steps,
        prefix=calc_id,
        hyd_file=hyd_file,
    )

    rust_data = _extract_and_export_msx(
        msx_inp=msx_inp,
        msx_bin=msx_bin,
        output_dir=output_dir,
        prefix=calc_id,
        link_entries=meta.get("link_entries", {}),
    )

    rust_summary = {
        "enabled": True,
        "model": "iron_rust_bernats2012",
        "msx_file": str(msx_path),
        "msx_rpt": str(msx_rpt),
        "msx_bin": str(msx_bin),
        "hydraulic_time_step_s": hyd_step_seconds,
        "simulate_steps": simulate_steps,
        "hydraulic_mode": hyd_mode,
        "hydraulic_file": str(hyd_file) if hyd_file is not None else None,
        **rust_data["summary"],
    }
    rust_summary_path = output_dir / f"{calc_id}-rust-summary.json"
    _save_json(rust_summary_path, rust_summary)

    result = base_response.setdefault("result", {})
    result["rust_msx"] = rust_summary
    result["rust_msx"]["summary_file"] = str(rust_summary_path)
    if "pipe_rust" in result:
        del result["pipe_rust"]
    _merge_rust_into_pipe_objects(result, rust_data["pipe_rust"], rust_summary["species"])

    _save_json(response_path, base_response)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run EPANET + MSX rust model and merge into response JSON.")
    parser.add_argument("--request", required=True, help="Path to request JSON.")
    parser.add_argument("--response", required=True, help="Path to merged response JSON.")
    parser.add_argument("--response-in", required=False, help="Path to existing hydraulic response JSON.")
    parser.add_argument("--dll", required=False, help="Path to epanet2.dll.")
    parser.add_argument("--msx", required=True, help="Path to rust MSX model file.")
    parser.add_argument("--run-dir", required=True, help="Directory for intermediate model files.")
    parser.add_argument("--output-dir", required=False, help="Directory for rust csv/summary outputs.")
    parser.add_argument("--hyd-step-seconds", required=False, type=int, help="Override hydraulic time step in seconds.")
    parser.add_argument("--simulate-steps", required=False, type=int, help="Override simulation steps.")
    args = parser.parse_args()

    request_path = Path(args.request).resolve()
    response_path = Path(args.response).resolve()
    response_in_path = Path(args.response_in).resolve() if args.response_in else None
    dll_path = Path(args.dll).resolve() if args.dll else None
    msx_path = Path(args.msx).resolve()
    run_dir = Path(args.run_dir).resolve()
    output_dir = Path(args.output_dir).resolve() if args.output_dir else response_path.parent.resolve()

    if not request_path.exists():
        raise FileNotFoundError(str(request_path))
    if not msx_path.exists():
        raise FileNotFoundError(str(msx_path))

    if response_in_path is not None:
        if not response_in_path.exists():
            raise FileNotFoundError(str(response_in_path))
        run_rust_pipeline_from_response(
            request_path=request_path,
            response_in_path=response_in_path,
            response_path=response_path,
            msx_path=msx_path,
            run_dir=run_dir,
            output_dir=output_dir,
            hyd_step_seconds_override=args.hyd_step_seconds,
            simulate_steps_override=args.simulate_steps,
        )
    else:
        if dll_path is None:
            raise ValueError("--dll is required when --response-in is not provided.")
        if not dll_path.exists():
            raise FileNotFoundError(str(dll_path))
        run_rust_pipeline(
            request_path=request_path,
            response_path=response_path,
            dll_path=dll_path,
            msx_path=msx_path,
            run_dir=run_dir,
            output_dir=output_dir,
            hyd_step_seconds_override=args.hyd_step_seconds,
            simulate_steps_override=args.simulate_steps,
        )


if __name__ == "__main__":
    main()
