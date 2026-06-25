import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

import epanet_msx_rust_from_response


def _env_path(name: str, default: str) -> Path:
    return Path(os.getenv(name, default)).resolve()


DEFAULT_MSX = _env_path("RUST_MSX_PATH", r"d:\work\transient water\iron_rust_bernats2012.msx")
DEFAULT_WORK_ROOT = _env_path("RUST_RESPONSE_API_WORK_ROOT", r"d:\work\transient water\api_jobs_response")


class RustFromResponseRequest(BaseModel):
    request_data: Optional[Dict[str, Any]] = Field(
        None,
        description="可选：request JSON 内容。用于构建网络结构，优先于 response 内嵌 request。",
    )
    response_data: Dict[str, Any] = Field(..., description="已有水力 response JSON 内容")
    hydraulic_time_step_seconds: int = Field(3600, description="MSX 时间步(s)，默认 3600")
    simulate_steps: int = Field(1, description="MSX 步数，默认 1")
    require_response_hydraulics: bool = Field(True, description="是否强制使用 response 提供的水力文件")
    save_response_as: Optional[str] = Field(None, description="可选：在输出目录落盘的响应文件名")


class RustCalcResponse(BaseModel):
    code: int
    message: str
    calculate_id: str
    job_id: str
    work_dir: str
    response_file: Optional[str] = None
    result: Dict[str, Any]


app = FastAPI(title="MSX Rust From Response API", version="1.0.0")


@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "msx_exists": DEFAULT_MSX.exists(),
        "work_root": str(DEFAULT_WORK_ROOT),
    }


@app.post("/v1/calculate/rust/from-response", response_model=RustCalcResponse)
def calculate_rust_from_response(payload: RustFromResponseRequest) -> RustCalcResponse:
    if not DEFAULT_MSX.exists():
        raise HTTPException(status_code=500, detail=f"MSX model not found: {DEFAULT_MSX}")

    resp_data = payload.response_data
    req_data = payload.request_data
    embedded_req = resp_data.get("request_data") if isinstance(resp_data.get("request_data"), dict) else None
    calc_id = str(
        resp_data.get("calculate_id")
        or ((embedded_req or {}).get("calculate_id") if embedded_req else None)
        or "unknown"
    )
    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_id = f"{calc_id}_{now}_{uuid4().hex[:8]}"
    job_dir = (DEFAULT_WORK_ROOT / job_id).resolve()
    run_dir = (job_dir / "run").resolve()
    output_dir = (job_dir / "output").resolve()
    job_dir.mkdir(parents=True, exist_ok=True)

    response_in_path = job_dir / "response_in.json"
    response_path = job_dir / "response.json"
    request_path: Optional[Path] = None
    if req_data is not None:
        request_path = job_dir / "request.json"
        request_path.write_text(json.dumps(req_data, ensure_ascii=False, indent=2), encoding="utf-8")
    response_in_path.write_text(json.dumps(resp_data, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        epanet_msx_rust_from_response.run_rust_from_hydraulic_response(
            request_path=request_path,
            response_in_path=response_in_path,
            response_path=response_path,
            msx_path=DEFAULT_MSX,
            run_dir=run_dir,
            output_dir=output_dir,
            hyd_step_seconds=max(int(payload.hydraulic_time_step_seconds), 1),
            simulate_steps=max(int(payload.simulate_steps), 1),
            require_response_hydraulics=bool(payload.require_response_hydraulics),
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
    parser = argparse.ArgumentParser(description="Start MSX rust from-response API service")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8091)
    args = parser.parse_args()

    import uvicorn

    DEFAULT_WORK_ROOT.mkdir(parents=True, exist_ok=True)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
