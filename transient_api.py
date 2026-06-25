import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from transient_solver import run_transient_pipeline


def _env_path(name: str, default: str) -> Path:
    return Path(os.getenv(name, default)).resolve()


DEFAULT_DLL = _env_path(
    "EPANET_DLL_PATH",
    r"C:\Users\yjf95\AppData\Local\Packages\PythonSoftwareFoundation.Python.3.11_qbz5n2kfra8p0\LocalCache\local-packages\Python311\site-packages\wntr\epanet\libepanet\windows-x64\epanet2.dll",
)
DEFAULT_WORK_ROOT = _env_path("TRANSIENT_API_WORK_ROOT", r"d:\work\transient water\api_jobs_transient")


class TransientCalcRequest(BaseModel):
    calculate_id: str = Field(..., description="计算ID")
    calculate_config: Dict[str, Any] = Field(default_factory=dict, description="计算配置，瞬态参数位于 transient")
    calculate_param: Dict[str, Any] = Field(..., description="网络参数")
    callback_url: Optional[str] = Field(None, description="保留字段，当前版本不主动回调")


class TransientCalcResponse(BaseModel):
    code: int
    message: str
    calculate_id: str
    job_id: str
    work_dir: str
    response_file: Optional[str] = None
    result: Dict[str, Any]


app = FastAPI(title="Transient Water Hammer API", version="1.0.0")


@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "dll_exists": DEFAULT_DLL.exists(),
        "work_root": str(DEFAULT_WORK_ROOT),
        "solver": "transient_solver.v1",
    }


@app.post("/v1/calculate/transient", response_model=TransientCalcResponse)
def calculate_transient(payload: TransientCalcRequest) -> TransientCalcResponse:
    payload_data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
    calc_id = str(payload_data.get("calculate_id", "unknown"))
    transient_cfg = payload_data.get("calculate_config", {}).get("transient", {})
    initial_mode = str(transient_cfg.get("initial_mode", "epanet")).strip().lower() if isinstance(transient_cfg, dict) else "epanet"
    if initial_mode != "request" and not DEFAULT_DLL.exists():
        raise HTTPException(status_code=500, detail=f"EPANET DLL not found: {DEFAULT_DLL}")

    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_id = f"{calc_id}_{now}_{uuid4().hex[:8]}"
    job_dir = (DEFAULT_WORK_ROOT / job_id).resolve()
    run_dir = (job_dir / "run").resolve()
    output_dir = (job_dir / "output").resolve()
    job_dir.mkdir(parents=True, exist_ok=True)

    request_path = job_dir / "request.json"
    response_path = job_dir / "response.json"
    request_path.write_text(json.dumps(payload_data, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        run_transient_pipeline(
            request_path=request_path,
            response_path=response_path,
            dll_path=DEFAULT_DLL,
            run_dir=run_dir,
            output_dir=output_dir,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"transient calculation failed: {exc}") from exc

    response_data = json.loads(response_path.read_text(encoding="utf-8"))
    return TransientCalcResponse(
        code=1,
        message="ok",
        calculate_id=calc_id,
        job_id=job_id,
        work_dir=str(job_dir),
        response_file=str(response_path),
        result=response_data.get("result", {}),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Start transient water hammer API service")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8092)
    args = parser.parse_args()

    import uvicorn

    DEFAULT_WORK_ROOT.mkdir(parents=True, exist_ok=True)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
