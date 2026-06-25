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

- 直接使用原始请求结构（与 `12152-request.json` 同结构）：
- `calculate_id`（必填，string）
- `calculate_config`（可选，object）
- `calculate_param`（必填，object）

服务端默认计算策略（自动补充/覆盖）：

- 固定按 1 小时计算：`hydraulic_time_step = 1`
- 固定只取 1 个点：`hydraulic_simulate_steps = 1`

请求体模板：

```json
{
  "calculate_id": "12152",
  "calculate_config": {},
  "calculate_param": {
    "sources": [],
    "sinks": [],
    "pipes": [],
    "twoways": [],
    "tees": [],
    "valve_on_offs": [],
    "booster_dps": [],
    "plugs": []
  },
  "callback_url": null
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

调用原则（重要）：

- `request_data` 的职责：仅用于构建网络结构（拓扑、管段参数、映射关系）。
- `response_data` 的职责：提供已计算好的水力文件路径（`hyd_file` 等），供 MSX 直接复用流场。
- 当 `require_response_hydraulics=true`（默认）时，若 `response_data` 中找不到有效水力文件路径，将直接返回错误，不会回退到重算水力。
- 建议生产环境始终保持 `require_response_hydraulics=true`，确保铁锈计算严格基于上游水力结果。

请求体字段：

- `request_data`（可选，object）：用于构建网络结构；若不提供则从 `response_data` 内提取（`request_data` / `request` / `origin_request` / 顶层 `calculate_param`）
- `response_data`（必填，object）：已有水力结果 response；当 `require_response_hydraulics=true` 时，需提供可用水力文件路径（支持 `hyd_file` / `hydraulic_file` / `result.hydraulic.path`）
- `hydraulic_time_step_seconds`（可选，int，默认 `3600`）
- `simulate_steps`（可选，int，默认 `1`）
- `require_response_hydraulics`（可选，bool，默认 `true`）：强制使用 response 指定的水力文件，缺失则报错
- `save_response_as`（可选，string）：将结果另存到输出目录的文件名

请求体模板：

```json
{
  "request_data": {
    "calculate_id": "12152",
    "calculate_config": {},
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
    "hyd_file": "D:\\work\\transient water\\api_jobs\\12152\\model.out",
    "code": 1,
    "message": null,
    "result": {}
  },
  "hydraulic_time_step_seconds": 3600,
  "simulate_steps": 1,
  "require_response_hydraulics": true,
  "save_response_as": "api-selftest-response.json"
}
```

最小可用请求（`request` 已内嵌在 `response_data`）：

```json
{
  "response_data": {
    "calculate_id": "12152",
    "request_data": {
      "calculate_id": "12152",
      "calculate_config": {},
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
    "hyd_file": "D:\\work\\transient water\\api_jobs\\12152\\model.out",
    "code": 1,
    "result": {}
  }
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
  -d "{\"calculate_id\": \"12152\", \"calculate_config\": {}, \"calculate_param\": {\"sources\": [], \"sinks\": [], \"pipes\": [], \"twoways\": [], \"tees\": [], \"valve_on_offs\": [], \"booster_dps\": [], \"plugs\": []}}"
```

## 4.2 curl（服务 B）

```bash
curl -X POST "http://127.0.0.1:8091/v1/calculate/rust/from-response" \
  -H "Content-Type: application/json" \
  -d "{\"request_data\":{\"calculate_id\":\"12152\",\"calculate_config\":{},\"calculate_param\":{\"sources\":[],\"sinks\":[],\"pipes\":[],\"twoways\":[],\"tees\":[],\"valve_on_offs\":[],\"booster_dps\":[],\"plugs\":[]}},\"response_data\":{\"calculate_id\":\"12152\",\"hyd_file\":\"D:\\\\work\\\\transient water\\\\api_jobs\\\\12152\\\\model.out\",\"code\":1,\"message\":null,\"result\":{}},\"hydraulic_time_step_seconds\":3600,\"simulate_steps\":1,\"require_response_hydraulics\":true}"
```

常见错误：

- `calculation failed: response hyd file not found ...`
- 含义：`response_data` 里没有可解析且实际存在的水力文件路径，或路径文件不存在。
- 处理：确认 `hyd_file`（或 `hydraulic_file` / `result.hydraulic.path`）为服务机器上的绝对路径，且文件可读。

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


---

## 7. 服务 C：瞬态水锤独立计算服务

### 7.1 服务与端口

- 启动脚本：`transient_api.py`
- 默认端口：`8092`
- 主要路由：
  - `GET /health`
  - `POST /v1/calculate/transient`

启动命令：

```bash
python transient_api.py --host 0.0.0.0 --port 8092
```

### 7.2 环境变量

- `EPANET_DLL_PATH`：EPANET 动态库路径，用于生成瞬态初始稳态。
- `TRANSIENT_API_WORK_ROOT`：瞬态任务输出根目录，默认 `d:\work\transient water\api_jobs_transient`。

### 7.3 输入配置

瞬态参数放在 `calculate_config.transient` 下，网络结构继续复用现有 `calculate_param`：

```json
{
  "calculate_id": "transient-demo",
  "calculate_config": {
    "transient": {
      "duration_s": 60,
      "dt_s": 0.05,
      "wave_speed_mps": 1000,
      "friction_model": "steady",
      "cavitation": {
        "model": "dvcm",
        "vapor_pressure_pa": 2339,
        "volume_tolerance_m3": 1e-10,
        "rejoin": {
          "model": "joukowsky_limited",
          "coefficient": 1.0,
          "max_delta_head_m": 30
        }
      },
      "protection_devices": [
        {
          "type": "relief_valve",
          "node_id": "N2",
          "set_head_m": 250,
          "conductance_m3s_per_sqrt_m": 0.2,
          "max_flow_m3s": 2.0
        }
      ],
      "events": [
        {
          "type": "valve_close",
          "target": "100002338",
          "boundary": "end",
          "start_s": 0,
          "duration_s": 5,
          "final_factor": 0
        }
      ],
      "output": {
        "monitor_links": ["P100002338_0"],
        "profile_links": ["P100002338_0"],
        "timeseries_interval_s": 0.5,
        "profile_interval_s": 5
      }
    }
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
}
```

事件类型：

- `valve_close` / `valve_open`：阀门关闭或开启曲线。
- `pump_trip` / `pump_start`：泵停或泵启曲线。
- `target` 支持瞬态 link id、业务 `tp_id` 或名称匹配。
- `boundary` 可选 `start` / `end` / `auto`，默认对阀门和泵事件作用在 `end`。

泵阀高级配置：

- 阀门支持 `opening_curve`：`linear`、`quick_open`、`equal_percentage`、自定义 `points`。
- 阀门支持 `loss_curve`：`default_gate_valve`、`linear_cv`、`equal_percentage`、自定义开度-导通系数点表。
- 阀门默认使用 `terminal_loss` 端点局部阻力边界；需要旧版导通近似时可设置 `valve_model: "inline_conductance"`。
- `loss_curve` 可配置 `full_open_k`、`max_k` 或 `k_points`，用于开度到局部阻力系数 `K` 的转换。
- 泵支持 `speed_curve`：`linear`、`exponential_decay`、自定义 `points`。
- 泵支持 `speed_curve.mode: "dynamic_inertia"`，使用 `inertia_time_s` 根据上一时刻流量递推简化转速。
- 泵支持 `pump_curve.points`：按 `flow_m3s/head_m` 点表估算当前转速下的泵扬程。
- 泵支持 `check_valve.mode`：`none`、`instant_close`、`reverse_flow_close`。
- 空化支持 `cavitation.model`：`pressure_clamp`、`dvcm`、`none`。
- `pressure_clamp` 在压力低于 `vapor_pressure_pa` 时钳制到汽化压力并记录等效体积，兼容原有结果。
- `dvcm` 在管内 MOC 网格点、单连接强制流量端点和多管 junction 分别计算空化腔状态，积分空化体积，并记录形成、增长、收缩、塌陷和水柱重新结合过程。
- 空化塌陷使用步内时间插值，输出 `collapse_fraction` 和 `collapse_time_s`，减少时间步末瞬时塌陷造成的质量残差。
- DVCM 重聚支持 `rejoin.model: "blend"`（默认线性回接）和 `rejoin.model: "joukowsky_limited"`（受限 Joukowsky 型重聚压升），可配置 `coefficient`、`max_delta_head_m` 和 `time_weighted`。
- `volume_tolerance_m3` 用于判定空化腔形成和塌陷，默认 `1e-10 m3`。
- 节点保护设备支持 `protection_devices`：`relief_valve`、`air_valve`、`surge_tank`。
- 泄压阀支持 `set_head_m` / `set_pressure_pa` / `set_gauge_pressure_pa`、`conductance_m3s_per_sqrt_m`、`max_flow_m3s`。
- 空气阀支持 `open_head_m` / `open_pressure_pa`、进气流量系数和最大进气量，低压时提供压力下限。
- 稳压罐支持 `initial_head_m`、`tank_area_m2`、连接流量系数、最大交换流量和水位上下限。

阀门示例：

```json
{
  "type": "valve_close",
  "target": "100002338",
  "start_s": 0,
  "duration_s": 8,
  "opening_curve": {
    "mode": "equal_percentage",
    "initial_opening": 1.0,
    "final_opening": 0.0,
    "rangeability": 50
  },
  "loss_curve": {
    "mode": "default_gate_valve",
    "full_open_k": 0.2,
    "max_k": 100000000
  }
}
```

泵示例：

```json
{
  "type": "pump_trip",
  "target": "pump_tp_id",
  "start_s": 0,
  "duration_s": 5,
  "speed_curve": {
    "mode": "dynamic_inertia",
    "inertia_time_s": 2.0,
    "initial_speed_ratio": 1.0,
    "final_speed_ratio": 0.0
  },
  "pump_curve": {
    "points": [
      {"flow_m3s": 0.0, "head_m": 45},
      {"flow_m3s": 0.2, "head_m": 38},
      {"flow_m3s": 0.4, "head_m": 20}
    ]
  },
  "check_valve": {
    "mode": "reverse_flow_close"
  }
}
```

空化配置示例：

```json
{
  "cavitation": {
    "model": "dvcm",
    "vapor_pressure_pa": 2339,
    "volume_tolerance_m3": 1e-10,
    "rejoin": {
      "model": "joukowsky_limited",
      "coefficient": 1.0,
      "max_delta_head_m": 30,
      "time_weighted": false
    }
  }
}
```

保护设备示例：

```json
{
  "protection_devices": [
    {
      "type": "relief_valve",
      "node_id": "N2",
      "set_head_m": 250,
      "conductance_m3s_per_sqrt_m": 0.2,
      "max_flow_m3s": 2.0
    },
    {
      "type": "air_valve",
      "node_id": "N2",
      "open_head_m": 0,
      "conductance_m3s_per_sqrt_m": 0.2,
      "max_flow_m3s": 2.0
    },
    {
      "type": "surge_tank",
      "node_id": "N2",
      "initial_head_m": 98,
      "tank_area_m2": 20,
      "conductance_m3s_per_sqrt_m": 0.2,
      "max_flow_m3s": 1.0
    }
  ]
}
```

### 7.4 输出结构

成功响应的 `result.transient` 包含：

- `summary`：最大/最小压力、发生位置与时间、步长、事件数、CFL/波速调整信息、告警数。
- `node_envelopes`：节点压力与水头最大/最小包络。
- `link_envelopes`：管段流量、流速、端点压力包络。
- `profiles`：指定管段沿程 profile 的输出索引。
- `device_envelopes`：泵阀设备流量、压差和止回阀状态包络。
- `protection_envelopes`：泄压阀、空气阀、稳压罐的动作次数、最大交换流量、首个动作时刻和罐水位摘要。
- `event_timeline`：事件起止时间线。
- `risk_summary`：低压、倒流、止回阀关闭、空化记录、保护设备动作和工程检查数量。
- `cavitation_summary`：空化模型、管内/端点/junction 形成与塌陷次数、最大同时活动空化点数、最大水头亏缺、最大空化体积、重聚事件数、重聚压升和限幅次数。
- `protection_summary`：保护设备数量、动作次数、泄压阀开启次数、空气阀进气次数、稳压罐交换次数和最大交换流量。
- `mass_balance_summary`：全局质量残差、节点连续性残差和空化腔连续性残差摘要。
- `engineering_checks`：阀门关闭过快、泵停过快、倒流、汽化压力风险等工程诊断。
- `validation_summary` / `validation_metrics`：可选标准算例校核结果，支持 Joukowsky 峰值、波到达时间、压力边界、流量衰减、空化钳制和保护设备动作等指标。
- `warnings`：低压/汽化压力风险告警。
- `files`：节点时序、管段时序、泵阀设备时序、保护设备时序、包络、沿程 profile、空化生命周期 CSV、质量守恒 CSV 和完整报告 JSON 的文件路径。

### 7.5 标准算例回归

可运行标准算例套件：

```bash
python tools/run_transient_benchmark_suite.py
```

输出：

- `artifacts/transient_benchmarks/benchmarks.json`

可运行可视化回归：

```bash
python tools/run_transient_regression_plots.py
```

输出：

- `artifacts/transient_regression/valve_closure_comparison.png`
- `artifacts/transient_regression/pump_operation_comparison.png`
- `artifacts/transient_regression/protection_device_effects.png`
- `artifacts/transient_regression/cavitation_model_comparison.png`
- `artifacts/transient_regression/dvcm_location_lifecycle.png`
- `artifacts/transient_regression/scenario_pressure_summary.png`

可运行 DVCM 重聚时间步收敛对标：

```bash
python tools/run_transient_convergence_suite.py
```

输出：

- `artifacts/transient_convergence/convergence_metrics.csv`
- `artifacts/transient_convergence/dvcm_rejoin_convergence.png`
- `artifacts/transient_convergence/dvcm_rejoin_timeseries.png`
- `artifacts/transient_convergence/summary.json`

### 7.6 当前 v1 边界

- v1 使用一维弹性水柱 MOC 特征线法和稳态 Darcy-Weisbach 摩阻。
- 复用 EPANET 稳态水力作为初始条件；`initial_mode=request` 仅用于小样例/测试。
- 支持泵阀事件、管内/端点/junction DVCM、步内塌陷插值、受限 Joukowsky 型重聚压升、质量守恒诊断、泄压阀、空气阀和稳压罐简化模型。
- 当前多管 junction 使用集中空化腔近似；具有保护设备、定水头边界或复杂控制关系的节点仍保留兼容处理。保护设备自动选型和更精细的空气阀排气过程留作后续版本。
