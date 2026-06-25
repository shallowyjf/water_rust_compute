import argparse
from pathlib import Path
from typing import Optional

import epanet_msx_rust_adapter


def run_rust_from_hydraulic_response(
    request_path: Optional[Path],
    response_in_path: Path,
    response_path: Path,
    msx_path: Path,
    run_dir: Path,
    output_dir: Path,
    hyd_step_seconds: int = 3600,
    simulate_steps: int = 1,
    require_response_hydraulics: bool = False,
) -> None:
    epanet_msx_rust_adapter.run_rust_pipeline_from_response(
        request_path=request_path,
        response_in_path=response_in_path,
        response_path=response_path,
        msx_path=msx_path,
        run_dir=run_dir,
        output_dir=output_dir,
        hyd_step_seconds_override=hyd_step_seconds,
        simulate_steps_override=simulate_steps,
        require_response_hydraulics=require_response_hydraulics,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run MSX rust model from existing hydraulic response JSON."
    )
    parser.add_argument("--request", required=False, help="Path to request JSON. Optional when embedded in response.")
    parser.add_argument("--response-in", required=True, help="Path to existing hydraulic response JSON.")
    parser.add_argument("--response", required=True, help="Path to merged response JSON.")
    parser.add_argument("--msx", required=True, help="Path to rust MSX model file.")
    parser.add_argument("--run-dir", required=True, help="Directory for intermediate model files.")
    parser.add_argument("--output-dir", required=False, help="Directory for rust csv/summary outputs.")
    parser.add_argument(
        "--hyd-step-seconds",
        required=False,
        type=int,
        default=3600,
        help="Hydraulic time step in seconds. Default: 3600 (1h).",
    )
    parser.add_argument(
        "--simulate-steps",
        required=False,
        type=int,
        default=1,
        help="Simulation steps. Default: 1.",
    )
    parser.add_argument(
        "--require-response-hydraulics",
        action="store_true",
        help="Require using hydraulic file from response; fail if not present.",
    )
    args = parser.parse_args()

    request_path = Path(args.request).resolve() if args.request else None
    response_in_path = Path(args.response_in).resolve()
    response_path = Path(args.response).resolve()
    msx_path = Path(args.msx).resolve()
    run_dir = Path(args.run_dir).resolve()
    output_dir = Path(args.output_dir).resolve() if args.output_dir else response_path.parent.resolve()

    if request_path is not None and not request_path.exists():
        raise FileNotFoundError(str(request_path))
    if not response_in_path.exists():
        raise FileNotFoundError(str(response_in_path))
    if not msx_path.exists():
        raise FileNotFoundError(str(msx_path))

    run_rust_from_hydraulic_response(
        request_path=request_path,
        response_in_path=response_in_path,
        response_path=response_path,
        msx_path=msx_path,
        run_dir=run_dir,
        output_dir=output_dir,
        hyd_step_seconds=max(int(args.hyd_step_seconds), 1),
        simulate_steps=max(int(args.simulate_steps), 1),
        require_response_hydraulics=bool(args.require_response_hydraulics),
    )


if __name__ == "__main__":
    main()
