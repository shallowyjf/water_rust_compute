import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

import epanet_msx_rust_adapter


def _env_path(name: str, default: str) -> Path:
    return Path(os.getenv(name, default)).resolve()


DEFAULT_DLL = _env_path(
    "EPANET_DLL_PATH",
    r"C:\Users\yjf95\AppData\Local\Packages\PythonSoftwareFoundation.Python.3.11_qbz5n2kfra8p0\LocalCache\local-packages\Python311\site-packages\wntr\epanet\libepanet\windows-x64\epanet2.dll",
)
DEFAULT_MSX = _env_path("RUST_MSX_PATH", r"d:\work\transient water\iron_rust_bernats2012.msx")
DEFAULT_WORK_ROOT = _env_path("RUST_API_WORK_ROOT", r"d:\work\transient water\api_jobs")


class RustCalcRequest(BaseModel):
    request_data: Dict[str, Any] = Field(..., description="与 12152-request.json 同结构")
    hydraulic_time_step_seconds: Optional[int] = Field(None, description="覆盖时间步(s)")
    simulate_steps: Optional[int] = Field(None, description="覆盖模拟步数")
    save_response_as: Optional[str] = Field(None, description="可选：在输出目录落盘的响应文件名")


class RustCalcResponse(BaseModel):
    code: int
    message: str
    calculate_id: str
    job_id: str
    work_dir: str
    response_file: Optional[str] = None
    result: Dict[str, Any]


app = FastAPI(title="EPANET + MSX Rust From Request API", version="1.0.0")


@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "dll_exists": DEFAULT_DLL.exists(),
        "msx_exists": DEFAULT_MSX.exists(),
        "work_root": str(DEFAULT_WORK_ROOT),
    }


@app.post("/v1/calculate/rust", response_model=RustCalcResponse)
@app.post("/v1/calculate/rust/from-request", response_model=RustCalcResponse)
def calculate_rust(payload: RustCalcRequest) -> RustCalcResponse:
    if not DEFAULT_DLL.exists():
        raise HTTPException(status_code=500, detail=f"EPANET DLL not found: {DEFAULT_DLL}")
    if not DEFAULT_MSX.exists():
        raise HTTPException(status_code=500, detail=f"MSX model not found: {DEFAULT_MSX}")

    req_data = payload.request_data
    calc_id = str(req_data.get("calculate_id", "unknown"))
    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_id = f"{calc_id}_{now}_{uuid4().hex[:8]}"
    job_dir = (DEFAULT_WORK_ROOT / job_id).resolve()
    run_dir = (job_dir / "run").resolve()
    output_dir = (job_dir / "output").resolve()
    job_dir.mkdir(parents=True, exist_ok=True)

    request_path = job_dir / "request.json"
    response_path = job_dir / "response.json"
    request_path.write_text(json.dumps(req_data, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        epanet_msx_rust_adapter.run_rust_pipeline(
            request_path=request_path,
            response_path=response_path,
            dll_path=DEFAULT_DLL,
            msx_path=DEFAULT_MSX,
            run_dir=run_dir,
            output_dir=output_dir,
            hyd_step_seconds_override=payload.hydraulic_time_step_seconds,
            simulate_steps_override=payload.simulate_steps,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"calculation failed: {exc}") from exc

    response_data = json.loads(response_path.read_text(encoding="utf-8"))
    save_path: Optional[Path] = None
    if payload.save_response_as:
        save_path = output_dir / payload.save_response_as
        save_path.write_text(json.dumps(response_data, ensure_ascii=False, indent=2), encoding="utf-8")

    return RustCalcResponse(
        code=1,
        message="ok",
        calculate_id=calc_id,
        job_id=job_id,
        work_dir=str(job_dir),
        response_file=str(save_path) if save_path else str(response_path),
        result=response_data.get("result", {}),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Start EPANET + MSX rust from-request API service")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()

    import uvicorn

    DEFAULT_WORK_ROOT.mkdir(parents=True, exist_ok=True)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
