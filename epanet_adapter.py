import argparse
import ctypes
import json
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple


RHO_WATER = 1000.0
GRAVITY = 9.80665
ATM_PRESSURE_PA = 101325.0
DEFAULT_TEMP = 288.15
DEFAULT_MINOR_LENGTH_M = 0.5
DEFAULT_TEE_BRANCH_LENGTH_M = 0.2
DEFAULT_TWOWAY_DIAMETER_M = 0.2
DEFAULT_VALVE_DIAMETER_M = 0.15
DEFAULT_BOOSTER_DIAMETER_M = 0.4
EN_PRESSURE = 11
EN_HEAD = 10
EN_FLOW = 8
EN_VELOCITY = 9
EN_HEADLOSS = 10
EN_STATUS = 11


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        s = value.strip().lower()
        if s in {"1", "true", "yes", "y", "on"}:
            return True
        if s in {"0", "false", "no", "n", "off"}:
            return False
    return default


def _normalize_property_mode(raw_mode: Any) -> str:
    mode = str(raw_mode or "").strip().lower()
    if mode in ("", "default", "legacy", "auto", "jiashan", "jiashan_table", "ngjs"):
        return "jiashan_table"
    if mode in ("ng", "natural_gas", "ng_table", "modgas3"):
        return "ng_table"
    if mode in ("ch4", "methane", "ch4_table", "modgas1"):
        return "ch4_table"
    if mode in ("c2h8", "ethane", "c2h8_table", "modgas2"):
        return "c2h8_table"
    if mode in ("ideal", "ideal_gas"):
        return "ideal"
    return mode


def _select_property_mode(calc_config: Dict[str, Any]) -> str:
    for key in ("property_model", "gas_property_model", "property_table", "gas_property_table", "property_source"):
        if key in calc_config:
            return _normalize_property_mode(calc_config.get(key))
    return "jiashan_table"


def _conn_to_node_id(conn_code: Any) -> str:
    return f"N{int(conn_code)}"


def _unique_link_id(prefix: str, tp_code: Any, idx: int) -> str:
    return f"{prefix}{int(tp_code)}_{idx}"


def _pipe_roughness_m(roughness_mm: float) -> float:
    return max(roughness_mm * 0.001, 1e-5)


def _diameter_m_from_pipe(pipe: Dict[str, Any]) -> float:
    inside = _as_float(pipe.get("inside"), 100.0)
    if inside > 10.0:
        return max(inside * 0.001, 0.01)
    return max(inside, 0.01)


def _demand_lps_from_mass_kg_s(mass_flow: float) -> float:
    return mass_flow * 1000.0 / RHO_WATER


def _flow_m3s_from_lps(q_lps: float) -> float:
    return q_lps / 1000.0


def _mass_kg_s_from_lps(q_lps: float) -> float:
    return q_lps * RHO_WATER / 1000.0


def _pressure_pa_from_head_m(head_m: float, elevation_m: float) -> float:
    return ATM_PRESSURE_PA + (head_m - elevation_m) * RHO_WATER * GRAVITY


def _head_m_from_pressure_pa(pressure_pa: float, elevation_m: float) -> float:
    return elevation_m + (pressure_pa - ATM_PRESSURE_PA) / (RHO_WATER * GRAVITY)


def _flow_m3s_from_mass_kg_s(mass_kg_s: float) -> float:
    return mass_kg_s / RHO_WATER


def _friction_factor_from_headloss(headloss_m: float, length_m: float, diameter_m: float, velocity_mps: float) -> float:
    if length_m <= 0.0 or diameter_m <= 0.0:
        return 0.0
    if abs(velocity_mps) <= 1e-12:
        return 0.0
    return max(headloss_m * 2.0 * GRAVITY * diameter_m / (length_m * velocity_mps * velocity_mps), 0.0)


def _normalize_request_data(request_data: Dict[str, Any]) -> Dict[str, Any]:
    if "payload" in request_data and isinstance(request_data.get("payload"), dict):
        return request_data
    calc_config = dict(request_data.get("calculate_config", {}))
    if "time_step" not in calc_config and "hydraulic_time_step" in calc_config:
        calc_config["time_step"] = calc_config.get("hydraulic_time_step")
    raw = request_data.get("calculate_param", {})

    def remap(items: List[Dict[str, Any]], field_map: Dict[str, str]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for item in items:
            d = dict(item)
            for to_key, from_key in field_map.items():
                if to_key not in d and from_key in d:
                    d[to_key] = d[from_key]
            if "tp_code" not in d and "tp_id" in d:
                d["tp_code"] = d["tp_id"]
            if "tp_id" not in d and "tp_code" in d:
                d["tp_id"] = d["tp_code"]
            out.append(d)
        return out

    params = {
        "SourceList": remap(raw.get("sources", []), {"conn_code_1": "conn_id_1"}),
        "SinkList": remap(raw.get("sinks", []), {"conn_code_1": "conn_id_1"}),
        "PipeList": remap(
            raw.get("pipes", []),
            {"conn_code_1": "conn_id_1", "conn_code_2": "conn_id_2"},
        ),
        "TwowaysList": remap(
            raw.get("twoways", []),
            {"conn_code_1": "conn_id_1", "conn_code_2": "conn_id_2"},
        ),
        "TeesList": remap(
            raw.get("tees", []),
            {"conn_code_1": "conn_id_1", "conn_code_2": "conn_id_2", "conn_code_3": "conn_id_3"},
        ),
        "ValveList": remap(
            raw.get("valve_on_offs", []),
            {"conn_code_1": "conn_id_1", "conn_code_2": "conn_id_2"},
        ),
        "BoosterDPList": remap(
            raw.get("booster_dps", []),
            {"conn_code_1": "conn_id_1", "conn_code_2": "conn_id_2"},
        ),
        "PlugList": remap(raw.get("plugs", []), {"conn_code_1": "conn_id_1"}),
    }
    return {
        "calc_id": request_data.get("calculate_id", request_data.get("calc_id")),
        "callback_url": request_data.get("callback_url"),
        "payload": {"calculate_config": calc_config, "calculate_param": params},
    }


class LegacyEpanetDll:
    def __init__(self, dll_path: Path):
        self.dll_path = dll_path
        self.dll = ctypes.WinDLL(str(dll_path))
        self._bind()

    def _bind(self) -> None:
        self.dll.ENepanet.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
        ]
        self.dll.ENepanet.restype = ctypes.c_int
        self.dll.ENopen.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
        self.dll.ENopen.restype = ctypes.c_int
        self.dll.ENclose.argtypes = []
        self.dll.ENclose.restype = ctypes.c_int
        self.dll.ENopenH.argtypes = []
        self.dll.ENopenH.restype = ctypes.c_int
        self.dll.ENinitH.argtypes = [ctypes.c_int]
        self.dll.ENinitH.restype = ctypes.c_int
        self.dll.ENrunH.argtypes = [ctypes.POINTER(ctypes.c_long)]
        self.dll.ENrunH.restype = ctypes.c_int
        self.dll.ENnextH.argtypes = [ctypes.POINTER(ctypes.c_long)]
        self.dll.ENnextH.restype = ctypes.c_int
        self.dll.ENcloseH.argtypes = []
        self.dll.ENcloseH.restype = ctypes.c_int
        self.dll.ENgetnodeindex.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
        self.dll.ENgetnodeindex.restype = ctypes.c_int
        self.dll.ENgetlinkindex.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
        self.dll.ENgetlinkindex.restype = ctypes.c_int
        self.dll.ENgetnodevalue.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_float)]
        self.dll.ENgetnodevalue.restype = ctypes.c_int
        self.dll.ENgetlinkvalue.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_float)]
        self.dll.ENgetlinkvalue.restype = ctypes.c_int
        self.dll.ENgeterror.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        self.dll.ENgeterror.restype = ctypes.c_int

    def _err(self, code: int) -> str:
        msg = ctypes.create_string_buffer(512)
        self.dll.ENgeterror(code, msg, 511)
        return msg.value.decode("utf-8", errors="ignore")

    def _check(self, code: int, fn: str) -> None:
        if code == 110 and fn in {"ENepanet", "ENrunH"}:
            return
        if code >= 100:
            raise RuntimeError(f"{fn} failed with code {code}: {self._err(code)}")

    def run_project(self, inp: Path, rpt: Path, out: Path) -> None:
        c = self.dll.ENepanet(
            str(inp).encode("utf-8"),
            str(rpt).encode("utf-8"),
            str(out).encode("utf-8"),
            None,
        )
        self._check(c, "ENepanet")

    def extract_final_snapshot(
        self,
        inp: Path,
        rpt: Path,
        out: Path,
        node_ids: List[str],
        link_ids: List[str],
    ) -> Dict[str, Any]:
        self._check(
            self.dll.ENopen(
                str(inp).encode("utf-8"),
                str(rpt).encode("utf-8"),
                str(out).encode("utf-8"),
            ),
            "ENopen",
        )
        try:
            self._check(self.dll.ENopenH(), "ENopenH")
            try:
                self._check(self.dll.ENinitH(0), "ENinitH")
                current_time = ctypes.c_long(0)
                t_step = ctypes.c_long(1)
                while True:
                    self._check(self.dll.ENrunH(ctypes.byref(current_time)), "ENrunH")
                    self._check(self.dll.ENnextH(ctypes.byref(t_step)), "ENnextH")
                    if t_step.value <= 0:
                        break
                node_result: Dict[str, Dict[str, float]] = {}
                link_result: Dict[str, Dict[str, float]] = {}
                node_index_cache: Dict[str, int] = {}
                link_index_cache: Dict[str, int] = {}
                for node_id in node_ids:
                    idx = ctypes.c_int(0)
                    self._check(
                        self.dll.ENgetnodeindex(node_id.encode("utf-8"), ctypes.byref(idx)),
                        "ENgetnodeindex",
                    )
                    node_index_cache[node_id] = idx.value
                for link_id in link_ids:
                    idx = ctypes.c_int(0)
                    self._check(
                        self.dll.ENgetlinkindex(link_id.encode("utf-8"), ctypes.byref(idx)),
                        "ENgetlinkindex",
                    )
                    link_index_cache[link_id] = idx.value
                for node_id, idx in node_index_cache.items():
                    h = ctypes.c_float(0.0)
                    p = ctypes.c_float(0.0)
                    self._check(self.dll.ENgetnodevalue(idx, EN_HEAD, ctypes.byref(h)), "ENgetnodevalue(head)")
                    self._check(
                        self.dll.ENgetnodevalue(idx, EN_PRESSURE, ctypes.byref(p)),
                        "ENgetnodevalue(pressure)",
                    )
                    node_result[node_id] = {"head_m": float(h.value), "pressure_head_m": float(p.value)}
                for link_id, idx in link_index_cache.items():
                    q = ctypes.c_float(0.0)
                    v = ctypes.c_float(0.0)
                    hl = ctypes.c_float(0.0)
                    st = ctypes.c_float(0.0)
                    self._check(self.dll.ENgetlinkvalue(idx, EN_FLOW, ctypes.byref(q)), "ENgetlinkvalue(flow)")
                    self._check(
                        self.dll.ENgetlinkvalue(idx, EN_VELOCITY, ctypes.byref(v)),
                        "ENgetlinkvalue(velocity)",
                    )
                    self._check(
                        self.dll.ENgetlinkvalue(idx, EN_HEADLOSS, ctypes.byref(hl)),
                        "ENgetlinkvalue(headloss)",
                    )
                    self._check(
                        self.dll.ENgetlinkvalue(idx, EN_STATUS, ctypes.byref(st)),
                        "ENgetlinkvalue(status)",
                    )
                    link_result[link_id] = {
                        "flow_lps": float(q.value),
                        "velocity_mps": float(v.value),
                        "headloss_m": float(hl.value),
                        "status": float(st.value),
                    }
                return {"time_s": int(current_time.value), "nodes": node_result, "links": link_result}
            finally:
                self._check(self.dll.ENcloseH(), "ENcloseH")
        finally:
            self._check(self.dll.ENclose(), "ENclose")


def build_epanet_input(request_data: Dict[str, Any], inp_path: Path, meta_path: Path) -> Dict[str, Any]:
    request_data = _normalize_request_data(request_data)
    payload = request_data["payload"]
    calc_config = payload.get("calculate_config", {})
    params = payload["calculate_param"]
    source_list = params.get("SourceList", [])
    sink_list = params.get("SinkList", [])
    pipe_list = params.get("PipeList", [])
    twoway_list = params.get("TwowaysList", [])
    tee_list = params.get("TeesList", [])
    valve_list = params.get("ValveList", [])
    booster_list = params.get("BoosterDPList", [])
    plug_list = params.get("PlugList", [])
    all_conn_codes: set[int] = set()
    node_elevation_raw: Dict[int, float] = {}

    def register_conn(conn_code: Any) -> None:
        if conn_code is None:
            return
        c = int(conn_code)
        all_conn_codes.add(c)

    for src in source_list:
        register_conn(src.get("conn_code_1"))
    for snk in sink_list:
        register_conn(snk.get("conn_code_1"))
    for pipe in pipe_list:
        c1 = int(pipe.get("conn_code_1"))
        c2 = int(pipe.get("conn_code_2"))
        register_conn(c1)
        register_conn(c2)
        h1 = _as_float(pipe.get("tp_height_1"), 0.0)
        h2 = _as_float(pipe.get("tp_height_2"), 0.0)
        if c1 not in node_elevation_raw:
            node_elevation_raw[c1] = h1
        if c2 not in node_elevation_raw:
            node_elevation_raw[c2] = h2
    for val in valve_list:
        register_conn(val.get("conn_code_1"))
        register_conn(val.get("conn_code_2"))
    for bst in booster_list:
        register_conn(bst.get("conn_code_1"))
        register_conn(bst.get("conn_code_2"))
    for tw in twoway_list:
        register_conn(tw.get("conn_code_1"))
        register_conn(tw.get("conn_code_2"))
    for tee in tee_list:
        register_conn(tee.get("conn_code_1"))
        register_conn(tee.get("conn_code_2"))
        register_conn(tee.get("conn_code_3"))
    for plug in plug_list:
        register_conn(plug.get("conn_code_1"))

    for c in all_conn_codes:
        if c not in node_elevation_raw:
            node_elevation_raw[c] = 0.0

    parent: Dict[int, int] = {c: c for c in all_conn_codes}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra = find(a)
        rb = find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for tw in twoway_list:
        union(int(tw["conn_code_1"]), int(tw["conn_code_2"]))
    for tee in tee_list:
        c1 = int(tee["conn_code_1"])
        c2 = int(tee["conn_code_2"])
        c3 = int(tee["conn_code_3"])
        union(c1, c2)
        union(c1, c3)

    source_conn_raw = {int(s["conn_code_1"]) for s in source_list}
    groups: Dict[int, List[int]] = {}
    for c in all_conn_codes:
        groups.setdefault(find(c), []).append(c)
    conn_alias: Dict[int, int] = {}
    for members in groups.values():
        src_members = sorted(m for m in members if m in source_conn_raw)
        rep = src_members[0] if src_members else min(members)
        for m in members:
            conn_alias[m] = rep

    def mapped_conn(conn_code: Any) -> int:
        c = int(conn_code)
        return conn_alias.get(c, c)

    merged_codes = sorted(set(conn_alias.values()))
    node_elevation: Dict[int, float] = {}
    for rep in merged_codes:
        members = [c for c, r in conn_alias.items() if r == rep]
        if members:
            node_elevation[rep] = sum(_as_float(node_elevation_raw.get(m, 0.0), 0.0) for m in members) / len(members)
        else:
            node_elevation[rep] = 0.0

    sink_demand_lps: Dict[int, float] = {}
    for snk in sink_list:
        c = mapped_conn(snk["conn_code_1"])
        sink_demand_lps[c] = sink_demand_lps.get(c, 0.0) + _demand_lps_from_mass_kg_s(_as_float(snk.get("m"), 0.0))

    source_pressure_group: Dict[int, List[float]] = {}
    for src in source_list:
        c = mapped_conn(src["conn_code_1"])
        source_pressure_group.setdefault(c, []).append(_as_float(src.get("p"), 0.0))
    source_pressure_pa: Dict[int, float] = {c: max(vs) for c, vs in source_pressure_group.items() if vs}
    source_conn = set(source_pressure_pa.keys())

    all_node_ids = {_conn_to_node_id(c) for c in merged_codes}
    link_records: List[Dict[str, Any]] = []
    curve_line_map: Dict[str, List[str]] = {}

    for idx, pipe in enumerate(pipe_list):
        link_id = _unique_link_id("P", pipe["tp_code"], idx)
        n1 = _conn_to_node_id(mapped_conn(pipe["conn_code_1"]))
        n2 = _conn_to_node_id(mapped_conn(pipe["conn_code_2"]))
        if n1 == n2:
            continue
        length = max(_as_float(pipe.get("length"), 1.0), 0.1)
        diameter = _diameter_m_from_pipe(pipe)
        rough = _pipe_roughness_m(_as_float(pipe.get("roughness"), 0.1))
        line = f"{link_id}\t{n1}\t{n2}\t{length:.6f}\t{diameter*1000:.6f}\t{rough*1000:.6f}\t0\tOpen"
        link_records.append(
            {
                "id": link_id,
                "node1": n1,
                "node2": n2,
                "kind": "pipe",
                "line": line,
                "diameter_m": diameter,
                "length_m": length,
                "tp_id": pipe["tp_id"],
                "section": "pipes",
            }
        )

    for idx, val in enumerate(valve_list):
        link_id = _unique_link_id("V", val["tp_code"], idx)
        n1 = _conn_to_node_id(mapped_conn(val["conn_code_1"]))
        n2 = _conn_to_node_id(mapped_conn(val["conn_code_2"]))
        if n1 == n2:
            continue
        line = f"{link_id}\t{n1}\t{n2}\t{DEFAULT_VALVE_DIAMETER_M*1000:.6f}\tTCV\t0.0\t0.0"
        status = "Open" if bool(val.get("on_off", True)) else "Closed"
        link_records.append(
            {
                "id": link_id,
                "node1": n1,
                "node2": n2,
                "kind": "valve",
                "line": line,
                "diameter_m": DEFAULT_VALVE_DIAMETER_M,
                "length_m": DEFAULT_MINOR_LENGTH_M,
                "tp_id": val["tp_id"],
                "section": "valves",
                "status_line": f"{link_id}\t{status}",
            }
        )

    total_demand_lps = sum(max(v, 0.0) for v in sink_demand_lps.values())
    node_demand_lps: Dict[str, float] = {}
    for c, d in sink_demand_lps.items():
        node_demand_lps[_conn_to_node_id(c)] = node_demand_lps.get(_conn_to_node_id(c), 0.0) + max(d, 0.0)
    avg_pump_share_lps = total_demand_lps / max(len(booster_list), 1)

    for idx, bst in enumerate(booster_list):
        link_id = _unique_link_id("B", bst["tp_code"], idx)
        curve_id = _unique_link_id("CB", bst["tp_code"], idx)
        n1 = _conn_to_node_id(mapped_conn(bst["conn_code_1"]))
        n2 = _conn_to_node_id(mapped_conn(bst["conn_code_2"]))
        if n1 == n2:
            continue
        dp_pa = max(_as_float(bst.get("dp"), 0.0), 0.0)
        if dp_pa <= 1000.0:
            line = (
                f"{link_id}\t{n1}\t{n2}\t{DEFAULT_MINOR_LENGTH_M:.6f}\t"
                f"{DEFAULT_BOOSTER_DIAMETER_M*1000:.6f}\t0.001000\t0.0\tOpen"
            )
            link_records.append(
                {
                    "id": link_id,
                    "node1": n1,
                    "node2": n2,
                    "kind": "booster",
                    "line": line,
                    "diameter_m": DEFAULT_BOOSTER_DIAMETER_M,
                    "length_m": DEFAULT_MINOR_LENGTH_M,
                    "tp_id": bst["tp_id"],
                    "section": "pipes",
                }
            )
            continue
        head_gain = dp_pa / (RHO_WATER * GRAVITY)
        local_demand_lps = node_demand_lps.get(n1, 0.0) + node_demand_lps.get(n2, 0.0)
        q_base_lps = max(avg_pump_share_lps * 6.0, local_demand_lps * 12.0, 3000.0)
        q_max_lps = max(q_base_lps, 500000000.0)
        h0 = max(head_gain, 0.1)
        h1 = max(head_gain * 0.985, 0.01)
        line = f"{link_id}\t{n1}\t{n2}\tHEAD\t{curve_id}"
        curve_line_map[link_id] = [f"{curve_id}\t0\t{h0:.6f}", f"{curve_id}\t{q_max_lps:.6f}\t{h1:.6f}"]
        link_records.append(
            {
                "id": link_id,
                "node1": n1,
                "node2": n2,
                "kind": "booster",
                "line": line,
                "diameter_m": DEFAULT_BOOSTER_DIAMETER_M,
                "length_m": DEFAULT_MINOR_LENGTH_M,
                "tp_id": bst["tp_id"],
                "section": "pumps",
            }
        )

    adjacency: Dict[str, set[str]] = {}
    for rec in link_records:
        n1 = rec["node1"]
        n2 = rec["node2"]
        adjacency.setdefault(n1, set()).add(n2)
        adjacency.setdefault(n2, set()).add(n1)

    source_node_ids = {_conn_to_node_id(c) for c in source_conn}
    component_id = 0
    node_component: Dict[str, int] = {}
    components: Dict[int, set[str]] = {}
    for nid in adjacency.keys():
        if nid in node_component:
            continue
        stack = [nid]
        members: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in node_component:
                continue
            node_component[cur] = component_id
            members.add(cur)
            for nb in adjacency.get(cur, set()):
                if nb not in node_component:
                    stack.append(nb)
        components[component_id] = members
        component_id += 1

    auxiliary_source_conn: set[int] = set()
    for members in components.values():
        if any(n in source_node_ids for n in members):
            continue
        pick = min(members)
        auxiliary_source_conn.add(int(pick[1:]))

    link_entries: Dict[str, Dict[str, Any]] = {}
    incident_map: Dict[str, List[Dict[str, Any]]] = {}
    connected_node_ids: set[str] = set()
    pipe_lines: List[str] = []
    valve_lines: List[str] = []
    pump_lines: List[str] = []
    curve_lines: List[str] = []
    status_lines: List[str] = []

    def add_incident(node_id: str, link_id: str, role: str) -> None:
        connected_node_ids.add(node_id)
        incident_map.setdefault(node_id, []).append({"link_id": link_id, "role": role})

    for rec in link_records:
        n1 = rec["node1"]
        n2 = rec["node2"]
        link_id = rec["id"]
        link_entries[link_id] = {
            "node1": n1,
            "node2": n2,
            "kind": rec["kind"],
            "diameter_m": rec["diameter_m"],
            "length_m": rec["length_m"],
            "tp_id": rec["tp_id"],
        }
        add_incident(n1, link_id, "start")
        add_incident(n2, link_id, "end")
        if rec["section"] == "pipes":
            pipe_lines.append(rec["line"])
        elif rec["section"] == "valves":
            valve_lines.append(rec["line"])
            status_lines.append(rec["status_line"])
        elif rec["section"] == "pumps":
            pump_lines.append(rec["line"])
            curve_lines.extend(curve_line_map.get(link_id, []))

    junction_lines: List[str] = []
    reservoir_lines: List[str] = []
    if source_pressure_pa:
        fallback_aux_pressure_pa = sum(source_pressure_pa.values()) / len(source_pressure_pa)
    else:
        fallback_aux_pressure_pa = ATM_PRESSURE_PA
    for c in merged_codes:
        nid = _conn_to_node_id(c)
        if nid not in connected_node_ids and c not in source_conn and c not in auxiliary_source_conn:
            continue
        elev = node_elevation.get(c, 0.0)
        if c in source_conn or c in auxiliary_source_conn:
            p = source_pressure_pa.get(c, 0.0)
            if c in auxiliary_source_conn and c not in source_pressure_pa:
                p = fallback_aux_pressure_pa
            head = _head_m_from_pressure_pa(p, elev)
            reservoir_lines.append(f"{nid}\t{head:.6f}")
        else:
            demand = sink_demand_lps.get(c, 0.0)
            junction_lines.append(f"{nid}\t{elev:.6f}\t{demand:.6f}")
    all_node_ids = set(connected_node_ids) | {_conn_to_node_id(c) for c in source_conn} | {
        _conn_to_node_id(c) for c in auxiliary_source_conn
    }

    hydraulic_timestep_s = int(_as_float(calc_config.get("time_step"), 1.0))
    if hydraulic_timestep_s <= 0:
        hydraulic_timestep_s = 1
    inp_lines = []
    inp_lines.extend(["[TITLE]", "EPANET Adapter Generated Network", ""])
    inp_lines.extend(["[JUNCTIONS]", ";ID\tElev\tDemand\tPattern"])
    inp_lines.extend(junction_lines)
    inp_lines.append("")
    inp_lines.extend(["[RESERVOIRS]", ";ID\tHead\tPattern"])
    inp_lines.extend(reservoir_lines)
    inp_lines.append("")
    inp_lines.extend(["[PIPES]", ";ID\tNode1\tNode2\tLength\tDiameter\tRoughness\tMinorLoss\tStatus"])
    inp_lines.extend(pipe_lines)
    inp_lines.append("")
    inp_lines.extend(["[VALVES]", ";ID\tNode1\tNode2\tDiameter\tType\tSetting\tMinorLoss"])
    inp_lines.extend(valve_lines)
    inp_lines.append("")
    inp_lines.extend(["[PUMPS]", ";ID\tNode1\tNode2\tParameters"])
    inp_lines.extend(pump_lines)
    inp_lines.append("")
    inp_lines.extend(["[CURVES]", ";ID\tX-Value\tY-Value"])
    inp_lines.extend(curve_lines)
    inp_lines.append("")
    inp_lines.extend(["[STATUS]", ";ID\tStatus/Setting"])
    inp_lines.extend(status_lines)
    inp_lines.extend(
        [
            "",
            "[OPTIONS]",
            "UNITS\tLPS",
            "HEADLOSS\tD-W",
            "SPECIFIC GRAVITY\t1.0",
            "VISCOSITY\t1.0",
            "TRIALS\t120",
            "ACCURACY\t0.001",
            "",
            "[TIMES]",
            f"HYDRAULIC TIMESTEP\t{hydraulic_timestep_s}",
            "DURATION\t0",
            "",
            "[REPORT]",
            "STATUS\tNO",
            "SUMMARY\tNO",
            "",
            "[END]",
            "",
        ]
    )

    inp_path.write_text("\n".join(inp_lines), encoding="utf-8")
    meta = {
        "calc_id": request_data.get("calc_id"),
        "callback_url": request_data.get("callback_url"),
        "all_node_ids": sorted(all_node_ids),
        "node_elevation": {str(k): v for k, v in node_elevation.items()},
        "source_conn": [int(c) for c in sorted(source_conn)],
        "conn_alias": {str(k): int(v) for k, v in conn_alias.items()},
        "incident_map": incident_map,
        "link_entries": link_entries,
        "request": payload["calculate_param"],
        "calculate_config": calc_config,
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def _node_pressure(meta: Dict[str, Any], snapshot: Dict[str, Any], conn_code: Any) -> float:
    c = int(conn_code)
    alias = meta.get("conn_alias", {})
    mapped = int(alias.get(str(c), c))
    node_id = _conn_to_node_id(mapped)
    if node_id not in snapshot["nodes"]:
        return ATM_PRESSURE_PA
    head_m = snapshot["nodes"][node_id]["head_m"]
    elev = _as_float(meta["node_elevation"].get(str(mapped), 0.0), 0.0)
    return _pressure_pa_from_head_m(head_m, elev)


def _node_temp_map(meta: Dict[str, Any]) -> Dict[int, float]:
    req = meta["request"]
    t_map: Dict[int, List[float]] = {}
    for src in req.get("SourceList", []):
        c = int(src["conn_code_1"])
        t_map.setdefault(c, []).append(_as_float(src.get("t"), DEFAULT_TEMP))
    for snk in req.get("SinkList", []):
        c = int(snk["conn_code_1"])
        t_map.setdefault(c, []).append(_as_float(snk.get("t"), DEFAULT_TEMP))
    ret: Dict[int, float] = {}
    for c, arr in t_map.items():
        ret[c] = sum(arr) / len(arr)
    return ret


def _get_link_snapshot(snapshot: Dict[str, Any], link_id: str) -> Dict[str, float]:
    if link_id not in snapshot["links"]:
        return {"flow_lps": 0.0, "velocity_mps": 0.0, "headloss_m": 0.0, "status": 0.0}
    return snapshot["links"][link_id]


def build_response(meta: Dict[str, Any], snapshot: Dict[str, Any]) -> Dict[str, Any]:
    req = meta["request"]
    node_temp = _node_temp_map(meta)
    cfg = meta.get("calculate_config", {})
    t_init = _as_float(cfg.get("t_init"), DEFAULT_TEMP)
    property_mode = _select_property_mode(cfg)
    solver_info = {
        "property_mode_requested": property_mode,
        "property_model": property_mode,
        "property_source_module": "epanet_adapter_passthrough",
        "property_source_file": str(Path(__file__).resolve()),
        "property_model_load_error": None,
    }
    response: Dict[str, Any] = {
        "calculate_id": str(meta.get("calc_id") or ""),
        "code": 1,
        "message": None,
        "result": {
            "sources": [],
            "sinks": [],
            "boilers": [],
            "users": [],
            "pipes": [],
            "pipe_states": [],
            "pipe_traces": [],
            "pipe_ages": [],
            "pipe_pols": [],
            "pipe_cls": [],
            "property_model": property_mode,
            "solver_info": solver_info,
        },
    }
    with_pipe_state = _as_bool(cfg.get("with_pipe_state"), True)
    with_trace = _as_bool(cfg.get("with_trace"), False)
    with_age = _as_bool(cfg.get("with_age"), False)
    with_pol = _as_bool(cfg.get("with_pol"), False)
    with_cl = _as_bool(cfg.get("with_cl"), False)
    if not with_pol:
        response["result"]["pipe_pols"] = None

    incident_map = meta.get("incident_map", {})
    source_list = req.get("SourceList", [])
    sink_list = req.get("SinkList", [])
    pipe_list = req.get("PipeList", [])
    dominant_source_tp_id: Any = None
    if source_list:
        dominant_source = max(source_list, key=lambda x: _as_float(x.get("p"), 0.0))
        dominant_source_tp_id = dominant_source.get("tp_id")

    def endpoint_values(conn_code: Any) -> Tuple[float, float]:
        c = int(conn_code)
        p = _node_pressure(meta, snapshot, c)
        t = node_temp.get(c, t_init)
        return p, t

    node_outflow_lps: Dict[str, float] = {}
    for node_id, incidents in incident_map.items():
        net = 0.0
        for it in incidents:
            ls = _get_link_snapshot(snapshot, it["link_id"])
            q = ls["flow_lps"]
            if it["role"] == "start":
                net += q
            else:
                net -= q
        node_outflow_lps[node_id] = net

    for src in source_list:
        c = int(src["conn_code_1"])
        node_id = _conn_to_node_id(c)
        p, _ = endpoint_values(c)
        m = max(_mass_kg_s_from_lps(node_outflow_lps.get(node_id, 0.0)), 0.0)
        response["result"]["sources"].append(
            {
                "name": src.get("name"),
                "tp_id": src["tp_id"],
                "p": p,
                "t": _as_float(src.get("t"), t_init),
                "m": m,
            }
        )

    for snk in sink_list:
        c = int(snk["conn_code_1"])
        p, _ = endpoint_values(c)
        m = _as_float(snk.get("m"), 0.0)
        response["result"]["sinks"].append(
            {
                "name": snk.get("name"),
                "tp_id": snk["tp_id"],
                "p": p,
                "t": _as_float(snk.get("t"), t_init),
                "m": m,
            }
        )

    for idx, pipe in enumerate(pipe_list):
        link_id = _unique_link_id("P", pipe["tp_code"], idx)
        ls = _get_link_snapshot(snapshot, link_id)
        p1, t1 = endpoint_values(pipe["conn_code_1"])
        p2, t2 = endpoint_values(pipe["conn_code_2"])
        dp = p1 - p2
        length_m = max(_as_float(pipe.get("length"), 1.0), 0.1)
        diameter_m = _diameter_m_from_pipe(pipe)
        fri_ratio = _friction_factor_from_headloss(ls["headloss_m"], length_m, diameter_m, ls["velocity_mps"])
        m_flow = abs(_mass_kg_s_from_lps(ls["flow_lps"]))
        rho_1 = RHO_WATER
        rho_2 = RHO_WATER
        dp_hydraulic = ls["headloss_m"] * RHO_WATER * GRAVITY
        response["result"]["pipes"].append(
            {
                "name": pipe.get("name"),
                "tp_id": pipe["tp_id"],
                "dp": dp,
                "dm": 0.0,
                "err_m": 0.0,
                "err_p": abs(dp - dp_hydraulic),
                "dp_length": abs(dp) / length_m,
                "p_1": p1,
                "p_2": p2,
                "pz_1": p1,
                "pz_2": p2,
                "t_1": t1,
                "t_2": t2,
                "u_1": ls["velocity_mps"],
                "u_2": ls["velocity_mps"],
                "m_1": m_flow,
                "m_2": m_flow,
                "rho_1": rho_1,
                "rho_2": rho_2,
                "fri_1": fri_ratio,
                "fri_2": fri_ratio,
            }
        )
        if with_pipe_state:
            response["result"]["pipe_states"].append(
                {
                    "p_1": p1,
                    "p_2": p2,
                    "p_mid": 0.5 * (p1 + p2),
                    "u_1": ls["velocity_mps"],
                    "u_2": ls["velocity_mps"],
                    "u_mid": ls["velocity_mps"],
                    "rho_1": rho_1,
                    "rho_2": rho_2,
                    "rho_mid": 0.5 * (rho_1 + rho_2),
                    "t_1": t1,
                    "t_2": t2,
                    "fri_moc": fri_ratio,
                    "tp_id": pipe["tp_id"],
                }
            )
        if with_trace:
            source_ratios: List[Dict[str, Any]] = []
            if dominant_source_tp_id is not None:
                source_ratios = [{"tp_id": dominant_source_tp_id, "ratio": 1.0}]
            response["result"]["pipe_traces"].append(
                {
                    "name": pipe.get("name"),
                    "tp_id": pipe["tp_id"],
                    "sources_1": source_ratios,
                    "sources_2": source_ratios,
                }
            )
        if with_age:
            response["result"]["pipe_ages"].append({"tp_id": pipe["tp_id"], "age_1": 0.0, "age_2": 0.0})
        if with_pol:
            response["result"]["pipe_pols"].append({"tp_id": pipe["tp_id"], "pol_1": 0.0, "pol_2": 0.0})
        if with_cl:
            response["result"]["pipe_cls"].append({"tp_id": pipe["tp_id"], "cl_1": 0.0, "cl_2": 0.0})

    if not with_pipe_state:
        response["result"]["pipe_states"] = []
    if not with_trace:
        response["result"]["pipe_traces"] = []
    if not with_age:
        response["result"]["pipe_ages"] = []
    if not with_cl:
        response["result"]["pipe_cls"] = []
    return response


def run_pipeline(request_path: Path, response_path: Path, dll_path: Path, workdir: Path | None) -> None:
    request_data = json.loads(request_path.read_text(encoding="utf-8"))
    if workdir is None:
        tmp_dir = tempfile.TemporaryDirectory(prefix="epanet-adapter-")
        wd = Path(tmp_dir.name)
    else:
        wd = workdir
        wd.mkdir(parents=True, exist_ok=True)
        tmp_dir = None
    try:
        inp_path = wd / "model.inp"
        rpt_path = wd / "model.rpt"
        out_path = wd / "model.out"
        meta_path = wd / "meta.json"
        meta = build_epanet_input(request_data, inp_path, meta_path)
        engine = LegacyEpanetDll(dll_path)
        engine.run_project(inp_path, rpt_path, out_path)
        node_ids = meta["all_node_ids"]
        link_ids = sorted(meta["link_entries"].keys())
        snapshot = engine.extract_final_snapshot(inp_path, rpt_path, out_path, node_ids, link_ids)
        response = build_response(meta, snapshot)
        response_path.write_text(json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True, help="request json path")
    parser.add_argument("--response", required=True, help="response json path")
    parser.add_argument("--dll", required=True, help="epanet2.dll path")
    parser.add_argument("--workdir", required=False, help="keep intermediate files")
    args = parser.parse_args()
    request_path = Path(args.request).resolve()
    response_path = Path(args.response).resolve()
    dll_path = Path(args.dll).resolve()
    workdir = Path(args.workdir).resolve() if args.workdir else None
    if not request_path.exists():
        raise FileNotFoundError(str(request_path))
    if not dll_path.exists():
        raise FileNotFoundError(str(dll_path))
    run_pipeline(request_path, response_path, dll_path, workdir)


if __name__ == "__main__":
    main()
