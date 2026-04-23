# API 使用说明（双服务拆分）

本文档说明两个可独立部署的 API：

- 服务 A：基于 `request` 走完整流程（EPANET + MSX）
- 服务 B：基于 `response` 仅执行 MSX 铁锈计算

---

## 1. 服务与端口

### 服务 A（From Request）

- 启动脚本：`epanet_msx_rust_api.py`
- 默认端口：`8090`
- 主要路由：
  - `GET /health`
  - `POST /v1/calculate/rust`
  - `POST /v1/calculate/rust/from-request`（与上面同逻辑别名）

启动命令：

```bash
python epanet_msx_rust_api.py --host 0.0.0.0 --port 8090
```

### 服务 B（From Response）

- 启动脚本：`epanet_msx_rust_from_response_api.py`
- 默认端口：`8091`
- 主要路由：
  - `GET /health`
  - `POST /v1/calculate/rust/from-response`

启动命令：

```bash
python epanet_msx_rust_from_response_api.py --host 0.0.0.0 --port 8091
```

---

## 2. 环境变量

### 服务 A（From Request）

- `EPANET_DLL_PATH`：EPANET 动态库路径（`epanet2.dll`）
- `RUST_MSX_PATH`：MSX 模型文件路径（如 `iron_rust_bernats2012.msx`）
- `RUST_API_WORK_ROOT`：任务输出根目录（默认 `d:\work\transient water\api_jobs`）

### 服务 B（From Response）

- `RUST_MSX_PATH`：MSX 模型文件路径
- `RUST_RESPONSE_API_WORK_ROOT`：任务输出根目录（默认 `d:\work\transient water\api_jobs_response`）

---

## 3. 接口定义

## 3.1 通用健康检查

### A：`GET /health`

示例响应：

```json
{
  "ok": true,
  "dll_exists": true,
  "msx_exists": true,
  "work_root": "D:\\work\\transient water\\api_jobs"
}
```

### B：`GET /health`

示例响应：

```json
{
  "ok": true,
  "msx_exists": true,
  "work_root": "D:\\work\\transient water\\api_jobs_response"
}
```

## 3.2 服务 A：完整流程计算

- 方法：`POST`
- 路径：`/v1/calculate/rust`（或 `/v1/calculate/rust/from-request`）
- `Content-Type`：`application/json`

请求体字段：

- `request_data`（必填，object）：完整请求 JSON（与原始计算请求结构一致）
- `hydraulic_time_step_seconds`（可选，int）：覆盖时间步（秒）
- `simulate_steps`（可选，int）：覆盖模拟步数
- `save_response_as`（可选，string）：将结果另存到输出目录的文件名

请求体模板：

```json
{
  "request_data": {
    "calculate_id": "12152",
    "calculate_config": {
      "hydraulic_time_step": 1,
      "hydraulic_simulate_steps": 24
    },
    "calculate_param": {
      "sources": [],
      "sinks": [],
      "pipes": [],
      "twoways": [],
      "tees": [],
      "valve_on_offs": [],
      "booster_dps": [],
      "plugs": []
    }
  },
  "hydraulic_time_step_seconds": 3600,
  "simulate_steps": 1,
  "save_response_as": "api-response.json"
}
```

成功响应模板：

```json
{
  "code": 1,
  "message": "ok",
  "calculate_id": "12152",
  "job_id": "12152_20260423_155906_a010cf93",
  "work_dir": "D:\\work\\transient water\\api_jobs\\12152_20260423_155906_a010cf93",
  "response_file": "D:\\work\\transient water\\api_jobs\\12152_20260423_155906_a010cf93\\response.json",
  "result": {}
}
```

错误响应（HTTP 500）：

```json
{
  "detail": "calculation failed: <错误信息>"
}
```

## 3.3 服务 B：基于 response 的铁锈计算

- 方法：`POST`
- 路径：`/v1/calculate/rust/from-response`
- `Content-Type`：`application/json`

请求体字段：

- `request_data`（必填，object）：用于网络建模和 link 映射
- `response_data`（必填，object）：已有水力结果 response，作为回写基础
- `hydraulic_time_step_seconds`（可选，int，默认 `3600`）
- `simulate_steps`（可选，int，默认 `1`）
- `save_response_as`（可选，string）：将结果另存到输出目录的文件名

请求体模板：

```json
{
  "request_data": {
    "calculate_id": "12152",
    "calculate_config": {
      "hydraulic_time_step": 1,
      "hydraulic_simulate_steps": 24
    },
    "calculate_param": {
      "sources": [],
      "sinks": [],
      "pipes": [],
      "twoways": [],
      "tees": [],
      "valve_on_offs": [],
      "booster_dps": [],
      "plugs": []
    }
  },
  "response_data": {
    "calculate_id": "12152",
    "code": 1,
    "message": null,
    "result": {}
  },
  "hydraulic_time_step_seconds": 3600,
  "simulate_steps": 1,
  "save_response_as": "api-selftest-response.json"
}
```

成功响应模板：

```json
{
  "code": 1,
  "message": "ok",
  "calculate_id": "12152",
  "job_id": "12152_20260423_160001_1234abcd",
  "work_dir": "D:\\work\\transient water\\api_jobs_response\\12152_20260423_160001_1234abcd",
  "response_file": "D:\\work\\transient water\\api_jobs_response\\12152_20260423_160001_1234abcd\\response.json",
  "result": {}
}
```

错误响应（HTTP 500）：

```json
{
  "detail": "calculation failed: <错误信息>"
}
```

---

## 4. 调用示例

## 4.1 curl（服务 A）

```bash
curl -X POST "http://127.0.0.1:8090/v1/calculate/rust" \
  -H "Content-Type: application/json" \
  -d "{\"request_data\": {\"calculate_id\": \"12152\", \"calculate_config\": {}, \"calculate_param\": {}}, \"simulate_steps\": 1}"
```

## 4.2 curl（服务 B）

```bash
curl -X POST "http://127.0.0.1:8091/v1/calculate/rust/from-response" \
  -H "Content-Type: application/json" \
  -d "{\"request_data\": {\"calculate_id\": \"12152\", \"calculate_config\": {}, \"calculate_param\": {}}, \"response_data\": {\"calculate_id\": \"12152\", \"code\": 1, \"message\": null, \"result\": {}}, \"hydraulic_time_step_seconds\": 3600, \"simulate_steps\": 1}"
```

---

## 5. 产物说明

每次调用都会在对应 `work_root` 下创建 `job_id` 目录，常见产物包括：

- `request.json`：请求入参落盘
- `response.json`：最终响应落盘
- `run/`：中间运行文件（`model.inp`、`*.msxbin`、`*.rpt` 等）
- `output/`：铁锈结果文件（`*-rust-summary.json`、`*-rust-node-*.csv`、`*-rust-link-*.csv`）

---

## 6. 在线文档

服务启动后可直接访问：

- Swagger UI：`http://<host>:<port>/docs`
- OpenAPI JSON：`http://<host>:<port>/openapi.json`

