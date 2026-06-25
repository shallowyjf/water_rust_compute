import math
import csv
import json
import tempfile
import unittest
from pathlib import Path

from transient_solver.models import ATM_PRESSURE_PA, GRAVITY, RHO_WATER, TransientLink, TransientNetwork, TransientNode
from transient_solver.pipeline import run_transient_pipeline
from transient_solver.solver import solve_transient


def single_pipe_network(flow_m3s: float = 0.5, kind: str = "pipe") -> TransientNetwork:
    nodes = {
        "N1": TransientNode(id="N1", elevation_m=0.0, fixed_head_m=100.0),
        "N2": TransientNode(id="N2", elevation_m=0.0),
    }
    links = {
        "L1": TransientLink(
            id="L1",
            start_node="N1",
            end_node="N2",
            length_m=1000.0,
            diameter_m=1.0,
            friction_factor=0.0,
            wave_speed_mps=1000.0,
            initial_flow_m3s=flow_m3s,
            initial_head_start_m=100.0,
            initial_head_end_m=100.0,
            kind=kind,
            tp_id=1001,
        )
    }
    return TransientNetwork(nodes=nodes, links=links)


def protection_test_network(kind: str = "pipe") -> TransientNetwork:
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
                kind=kind,
                tp_id=1001,
            )
        },
    )


def junction_cavitation_network() -> TransientNetwork:
    return TransientNetwork(
        nodes={
            "N1": TransientNode(id="N1", elevation_m=0.0, fixed_head_m=100.0),
            "J": TransientNode(id="J", elevation_m=0.0),
            "N2": TransientNode(id="N2", elevation_m=0.0),
        },
        links={
            "L1": TransientLink(
                id="L1",
                start_node="N1",
                end_node="J",
                length_m=500.0,
                diameter_m=0.5,
                friction_factor=0.01,
                wave_speed_mps=1000.0,
                initial_flow_m3s=0.25,
                initial_head_start_m=100.0,
                initial_head_end_m=99.0,
            ),
            "L2": TransientLink(
                id="L2",
                start_node="J",
                end_node="N2",
                length_m=500.0,
                diameter_m=0.5,
                friction_factor=0.01,
                wave_speed_mps=1000.0,
                initial_flow_m3s=0.25,
                initial_head_start_m=99.0,
                initial_head_end_m=98.0,
                kind="pump",
            ),
        },
    )


class TransientSolverTests(unittest.TestCase):
    def test_instant_valve_closure_matches_joukowsky_first_peak(self) -> None:
        network = single_pipe_network(flow_m3s=0.5)
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                network,
                {
                    "duration_s": 0.2,
                    "dt_s": 0.1,
                    "events": [
                        {
                            "type": "valve_close",
                            "target": "L1",
                            "boundary": "end",
                            "start_s": 0.0,
                            "duration_s": 0.0,
                        }
                    ],
                    "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"]},
                },
                Path(tmp),
            )

        area = math.pi * 1.0 * 1.0 / 4.0
        expected_delta_head = 1000.0 * 0.5 / (GRAVITY * area)
        expected_pressure = ATM_PRESSURE_PA + RHO_WATER * GRAVITY * (100.0 + expected_delta_head)
        node_env = {item["node_id"]: item for item in result["node_envelopes"]}
        self.assertAlmostEqual(node_env["N2"]["max_pressure_pa"], expected_pressure, delta=expected_pressure * 0.01)

    def test_pump_trip_event_reduces_flow_and_writes_files(self) -> None:
        network = single_pipe_network(flow_m3s=0.2, kind="pump")
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                network,
                {
                    "duration_s": 1.0,
                    "dt_s": 0.1,
                    "events": [
                        {
                            "type": "pump_trip",
                            "target": "1001",
                            "boundary": "end",
                            "start_s": 0.0,
                            "duration_s": 0.5,
                            "final_factor": 0.1,
                        }
                    ],
                    "output": {"monitor_links": ["L1"], "timeseries_interval_s": 0.2},
                },
                Path(tmp),
            )
            self.assertTrue(Path(result["files"]["node_envelopes_csv"]).exists())
            self.assertTrue(Path(result["files"]["report_json"]).exists())
            self.assertTrue(Path(result["files"]["device_timeseries_csv"]).exists())

        self.assertEqual(result["summary"]["event_count"], 1)
        link_env = {item["link_id"]: item for item in result["link_envelopes"]}
        self.assertLess(link_env["L1"]["min_flow_m3s"], 0.2)
        self.assertIn("device_envelopes", result)

    def test_unknown_event_target_fails_fast(self) -> None:
        network = single_pipe_network()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "target not found"):
                solve_transient(
                    network,
                    {
                        "duration_s": 1.0,
                        "dt_s": 0.1,
                        "events": [{"type": "valve_close", "target": "missing"}],
                    },
                    Path(tmp),
                )

    def test_invalid_time_step_fails_fast(self) -> None:
        network = single_pipe_network()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "dt_s must be > 0"):
                solve_transient(network, {"duration_s": 1.0, "dt_s": 0.0}, Path(tmp))

    def test_pipeline_request_initial_mode_writes_transient_response(self) -> None:
        request = {
            "calculate_id": "pipe-demo",
            "calculate_config": {
                "transient": {
                    "initial_mode": "request",
                    "duration_s": 0.2,
                    "dt_s": 0.1,
                    "wave_speed_mps": 1000,
                    "output": {"monitor_links": ["P100_0"]},
                }
            },
            "calculate_param": {
                "sources": [{"p": 300000, "conn_id_1": 1, "tp_id": 1}],
                "sinks": [{"m": 0.0, "conn_id_1": 2, "tp_id": 2}],
                "pipes": [{"conn_id_1": 1, "conn_id_2": 2, "length": 100, "inside": 0.2, "tp_id": 100}],
                "twoways": [],
                "tees": [],
                "valve_on_offs": [],
                "booster_dps": [],
                "plugs": [],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            request_path = root / "request.json"
            response_path = root / "response.json"
            request_path.write_text(json.dumps(request), encoding="utf-8")
            run_transient_pipeline(request_path, response_path, None, root / "run", root / "output")
            response = json.loads(response_path.read_text(encoding="utf-8"))

        self.assertEqual(response["code"], 1)
        self.assertIn("transient", response["result"])
        self.assertIn("summary", response["result"]["transient"])

    def test_valve_equal_percentage_outputs_opening_and_conductance(self) -> None:
        network = single_pipe_network(flow_m3s=0.3)
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                network,
                {
                    "duration_s": 1.0,
                    "dt_s": 0.1,
                    "events": [
                        {
                            "type": "valve_close",
                            "target": "L1",
                            "start_s": 0.0,
                            "duration_s": 1.0,
                            "opening_curve": {
                                "mode": "equal_percentage",
                                "initial_opening": 1.0,
                                "final_opening": 0.0,
                            },
                            "loss_curve": {"mode": "default_gate_valve"},
                        }
                    ],
                    "output": {"monitor_links": ["L1"], "timeseries_interval_s": 0.1},
                },
                Path(tmp),
            )
            device_csv = Path(result["files"]["device_timeseries_csv"]).read_text(encoding="utf-8")

        self.assertEqual(result["summary"]["event_count"], 1)
        self.assertEqual(len(result["device_envelopes"]), 1)
        self.assertIn("opening", device_csv)
        self.assertIn("conductance_factor", device_csv)
        self.assertIn("loss_coefficient", device_csv)

    def test_pump_trip_speed_curve_and_check_valve_diagnostics(self) -> None:
        network = single_pipe_network(flow_m3s=0.25, kind="pump")
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                network,
                {
                    "duration_s": 2.0,
                    "dt_s": 0.1,
                    "events": [
                        {
                            "type": "pump_trip",
                            "target": "L1",
                            "start_s": 0.0,
                            "duration_s": 1.0,
                            "speed_curve": {
                                "mode": "exponential_decay",
                                "inertia_time_s": 0.2,
                                "initial_speed_ratio": 1.0,
                                "final_speed_ratio": 0.0,
                            },
                            "pump_curve": {
                                "mode": "points",
                                "points": [
                                    {"flow_m3s": 0.0, "head_m": 40.0},
                                    {"flow_m3s": 0.25, "head_m": 30.0},
                                    {"flow_m3s": 0.5, "head_m": 5.0},
                                ],
                            },
                            "check_valve": {"mode": "instant_close"},
                        }
                    ],
                    "output": {"monitor_links": ["L1"], "timeseries_interval_s": 0.2},
                },
                Path(tmp),
            )

        self.assertGreater(result["risk_summary"]["check_valve_closed_count"], 0)
        checks = {item["type"] for item in result["engineering_checks"]}
        self.assertIn("fast_pump_trip", checks)
        device_env = result["device_envelopes"][0]
        self.assertIsNotNone(device_env["check_valve_closed_time_s"])

    def test_validation_metrics_report_joukowsky_pass(self) -> None:
        network = single_pipe_network(flow_m3s=0.5)
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                network,
                {
                    "duration_s": 0.2,
                    "dt_s": 0.1,
                    "events": [{"type": "valve_close", "target": "L1", "boundary": "end", "start_s": 0.0, "duration_s": 0.0}],
                    "validation": {
                        "cases": [
                            {
                                "type": "joukowsky_peak",
                                "name": "instant valve closure",
                                "node_id": "N2",
                                "initial_head_m": 100.0,
                                "initial_flow_m3s": 0.5,
                                "diameter_m": 1.0,
                                "wave_speed_mps": 1000.0,
                                "tolerance_pct": 1.0,
                            }
                        ]
                    },
                    "output": {"monitor_links": ["L1"]},
                },
                Path(tmp),
            )

        self.assertEqual(result["validation_summary"]["total"], 1)
        self.assertEqual(result["validation_summary"]["failed"], 0)
        self.assertTrue(result["validation_metrics"][0]["passed"])

    def test_dynamic_inertia_speed_is_stateful(self) -> None:
        network = single_pipe_network(flow_m3s=0.25, kind="pump")
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                network,
                {
                    "duration_s": 1.0,
                    "dt_s": 0.1,
                    "events": [
                        {
                            "type": "pump_trip",
                            "target": "L1",
                            "start_s": 0.0,
                            "duration_s": 1.0,
                            "speed_curve": {
                                "mode": "dynamic_inertia",
                                "inertia_time_s": 0.5,
                                "initial_speed_ratio": 1.0,
                                "final_speed_ratio": 0.0,
                            },
                        }
                    ],
                    "output": {"monitor_links": ["L1"], "timeseries_interval_s": 0.1},
                },
                Path(tmp),
            )
            with Path(result["files"]["device_timeseries_csv"]).open("r", encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh))

        speeds = [float(row["speed_ratio"]) for row in rows if row["speed_ratio"]]
        self.assertGreater(speeds[0], speeds[-1])
        self.assertLessEqual(min(speeds), 1.0)

    def test_cavitation_clamps_pressure_and_records_rows(self) -> None:
        network = TransientNetwork(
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
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                network,
                {
                    "duration_s": 5.0,
                    "dt_s": 0.05,
                    "events": [
                        {
                            "type": "pump_start",
                            "target": "L1",
                            "start_s": 0.5,
                            "duration_s": 3.0,
                            "speed_curve": {"mode": "linear", "initial_speed_ratio": 0.0, "final_speed_ratio": 1.0},
                        }
                    ],
                    "validation": {
                        "cases": [
                            {
                                "type": "cavitation_clamp",
                                "node_id": "N2",
                                "vapor_pressure_pa": 2339.0,
                                "tolerance_abs": 1.0e-6,
                                "min_row_count": 1,
                            }
                        ]
                    },
                    "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1},
                },
                Path(tmp),
            )
            cav_csv = Path(result["files"]["cavitation_csv"]).read_text(encoding="utf-8")

        self.assertGreater(result["cavitation_summary"]["row_count"], 0)
        self.assertGreater(result["risk_summary"]["cavitation_location_count"], 0)
        self.assertIn("approx_cavity_volume_m3", cav_csv)
        self.assertEqual(result["validation_summary"]["failed"], 0)
        self.assertTrue(result["validation_metrics"][0]["passed"])
        node_env = {item["node_id"]: item for item in result["node_envelopes"]}
        self.assertGreaterEqual(node_env["N2"]["min_pressure_pa"], 2339.0 - 1.0e-6)

    def test_cavitation_can_be_disabled_for_raw_negative_pressure_comparison(self) -> None:
        network = TransientNetwork(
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
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                network,
                {
                    "duration_s": 5.0,
                    "dt_s": 0.05,
                    "cavitation": {"model": "none"},
                    "events": [
                        {
                            "type": "pump_start",
                            "target": "L1",
                            "start_s": 0.5,
                            "duration_s": 3.0,
                            "speed_curve": {"mode": "linear", "initial_speed_ratio": 0.0, "final_speed_ratio": 1.0},
                        }
                    ],
                    "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1},
                },
                Path(tmp),
            )

        self.assertEqual(result["cavitation_summary"]["row_count"], 0)
        node_env = {item["node_id"]: item for item in result["node_envelopes"]}
        self.assertLess(node_env["N2"]["min_pressure_pa"], 0.0)

    def test_relief_valve_caps_overpressure_and_records_activation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                protection_test_network(),
                {
                    "duration_s": 5.0,
                    "dt_s": 0.05,
                    "events": [
                        {
                            "type": "valve_close",
                            "target": "L1",
                            "start_s": 0.5,
                            "duration_s": 2.0,
                            "opening_curve": {"mode": "linear", "initial_opening": 1.0, "final_opening": 0.0},
                            "loss_curve": {"mode": "default_gate_valve"},
                        }
                    ],
                    "protection_devices": [
                        {
                            "type": "relief_valve",
                            "node_id": "N2",
                            "set_head_m": 250.0,
                            "conductance_m3s_per_sqrt_m": 0.2,
                            "max_flow_m3s": 2.0,
                        }
                    ],
                    "validation": {"cases": [{"type": "protection_activation", "min_active_count": 1}]},
                    "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1},
                },
                Path(tmp),
            )
            protection_csv = Path(result["files"]["protection_timeseries_csv"]).read_text(encoding="utf-8")

        max_pressure_at_set_head = ATM_PRESSURE_PA + 250.0 * RHO_WATER * GRAVITY
        self.assertLessEqual(result["summary"]["max_pressure_pa"], max_pressure_at_set_head + 1.0e-6)
        self.assertGreater(result["risk_summary"]["relief_open_count"], 0)
        self.assertEqual(result["validation_summary"]["failed"], 0)
        self.assertIn("relief_flow_m3s", protection_csv)

    def test_air_valve_limits_vacuum_when_cavitation_clamp_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                protection_test_network(),
                {
                    "duration_s": 5.0,
                    "dt_s": 0.05,
                    "cavitation": {"model": "none"},
                    "events": [
                        {
                            "type": "valve_close",
                            "target": "L1",
                            "start_s": 0.5,
                            "duration_s": 2.0,
                            "opening_curve": {"mode": "linear", "initial_opening": 1.0, "final_opening": 0.0},
                            "loss_curve": {"mode": "default_gate_valve"},
                        }
                    ],
                    "protection_devices": [
                        {
                            "type": "air_valve",
                            "node_id": "N2",
                            "open_head_m": 0.0,
                            "conductance_m3s_per_sqrt_m": 0.2,
                            "max_flow_m3s": 2.0,
                        }
                    ],
                    "validation": {"cases": [{"type": "protection_activation", "min_active_count": 1}]},
                    "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1},
                },
                Path(tmp),
            )

        self.assertEqual(result["cavitation_summary"]["row_count"], 0)
        self.assertGreater(result["risk_summary"]["air_admission_count"], 0)
        self.assertGreaterEqual(result["summary"]["min_pressure_pa"], ATM_PRESSURE_PA - 1.0e-6)
        self.assertEqual(result["validation_summary"]["failed"], 0)

    def test_surge_tank_exchanges_flow_and_tracks_level(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                protection_test_network(kind="pump"),
                {
                    "duration_s": 5.0,
                    "dt_s": 0.05,
                    "events": [
                        {
                            "type": "pump_trip",
                            "target": "L1",
                            "start_s": 0.5,
                            "duration_s": 3.0,
                            "speed_curve": {
                                "mode": "exponential_decay",
                                "inertia_time_s": 1.0,
                                "initial_speed_ratio": 1.0,
                                "final_speed_ratio": 0.0,
                            },
                            "pump_curve": {
                                "points": [
                                    {"flow_m3s": 0.0, "head_m": 45.0},
                                    {"flow_m3s": 0.25, "head_m": 35.0},
                                    {"flow_m3s": 0.5, "head_m": 5.0},
                                ]
                            },
                            "check_valve": {"mode": "reverse_flow_close"},
                        }
                    ],
                    "protection_devices": [
                        {
                            "type": "surge_tank",
                            "node_id": "N2",
                            "initial_head_m": 98.0,
                            "tank_area_m2": 20.0,
                            "conductance_m3s_per_sqrt_m": 0.2,
                            "max_flow_m3s": 1.0,
                        }
                    ],
                    "validation": {"cases": [{"type": "protection_activation", "min_active_count": 1}]},
                    "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.1},
                },
                Path(tmp),
            )
            protection_csv = Path(result["files"]["protection_timeseries_csv"]).read_text(encoding="utf-8")

        self.assertGreater(result["risk_summary"]["tank_exchange_count"], 0)
        self.assertGreater(result["protection_envelopes"][0]["active_count"], 0)
        self.assertNotEqual(result["protection_envelopes"][0]["final_tank_head_m"], 98.0)
        self.assertEqual(result["validation_summary"]["failed"], 0)
        self.assertIn("tank_level_m", protection_csv)

    def test_dvcm_tracks_cavity_growth_collapse_and_mass_balance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                protection_test_network(kind="pump"),
                {
                    "duration_s": 5.0,
                    "dt_s": 0.05,
                    "cavitation": {"model": "dvcm", "volume_tolerance_m3": 1.0e-10},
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
                    "validation": {
                        "cases": [
                            {
                                "type": "cavitation_lifecycle",
                                "min_formed_count": 1,
                                "min_collapse_count": 1,
                                "min_max_cavity_volume_m3": 1.0e-6,
                            },
                            {
                                "type": "mass_balance",
                                "max_global_residual_m3": 0.01,
                                "max_junction_residual_m3s": 1.0e-9,
                                "max_cavity_continuity_residual_m3": 1.0e-12,
                            },
                        ]
                    },
                    "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.05},
                },
                Path(tmp),
            )
            cavitation_csv = Path(result["files"]["cavitation_csv"]).read_text(encoding="utf-8")
            mass_csv = Path(result["files"]["mass_balance_csv"]).read_text(encoding="utf-8")

        self.assertGreater(result["cavitation_summary"]["formed_count"], 0)
        self.assertGreater(result["cavitation_summary"]["collapse_count"], 0)
        self.assertGreater(result["cavitation_summary"]["max_cavity_volume_m3"], 0.0)
        self.assertLess(result["mass_balance_summary"]["max_cavity_continuity_residual_m3"], 1.0e-12)
        self.assertEqual(result["validation_summary"]["failed"], 0)
        self.assertIn("q_in_m3s", cavitation_csv)
        self.assertIn("global_residual_m3", mass_csv)

    def test_dvcm_rejoin_joukowsky_records_limited_pressure_impulse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                protection_test_network(kind="pump"),
                {
                    "duration_s": 5.0,
                    "dt_s": 0.05,
                    "cavitation": {
                        "model": "dvcm",
                        "volume_tolerance_m3": 1.0e-10,
                        "rejoin": {
                            "model": "joukowsky_limited",
                            "coefficient": 1.0,
                            "max_delta_head_m": 30.0,
                            "time_weighted": False,
                        },
                    },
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
                    "validation": {
                        "cases": [
                            {
                                "type": "cavitation_lifecycle",
                                "min_formed_count": 1,
                                "min_collapse_count": 1,
                            },
                            {
                                "type": "rejoin_pressure_bound",
                                "min_rejoin_event_count": 1,
                                "min_rejoin_impulse_count": 1,
                                "min_rejoin_delta_head_m": 1.0e-6,
                                "max_rejoin_delta_head_m": 30.0 + 1.0e-9,
                            },
                            {
                                "type": "mass_balance",
                                "max_global_residual_m3": 0.02,
                                "max_junction_residual_m3s": 1.0e-9,
                                "max_cavity_continuity_residual_m3": 1.0e-12,
                            },
                        ]
                    },
                    "output": {"monitor_nodes": ["N2"], "monitor_links": ["L1"], "timeseries_interval_s": 0.05},
                },
                Path(tmp),
            )
            cavitation_csv = Path(result["files"]["cavitation_csv"]).read_text(encoding="utf-8")

        cavitation_summary = result["cavitation_summary"]
        self.assertEqual(cavitation_summary["rejoin_model"], "joukowsky_limited")
        self.assertGreater(cavitation_summary["rejoin_event_count"], 0)
        self.assertGreater(cavitation_summary["rejoin_impulse_count"], 0)
        self.assertGreater(cavitation_summary["max_rejoin_delta_head_m"], 0.0)
        self.assertLessEqual(cavitation_summary["max_rejoin_delta_head_m"], 30.0 + 1.0e-9)
        self.assertEqual(result["validation_summary"]["failed"], 0)
        self.assertIn("rejoin_applied_delta_head_m", cavitation_csv)
        self.assertIn("rejoin_pressure_pa", cavitation_csv)

    def test_dvcm_tracks_endpoint_and_junction_cavities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = solve_transient(
                junction_cavitation_network(),
                {
                    "duration_s": 5.0,
                    "dt_s": 0.05,
                    "cavitation": {"model": "dvcm"},
                    "events": [
                        {
                            "type": "pump_trip",
                            "target": "L2",
                            "start_s": 0.5,
                            "duration_s": 1.0,
                            "speed_curve": {
                                "mode": "linear",
                                "initial_speed_ratio": 1.0,
                                "final_speed_ratio": 0.0,
                            },
                        }
                    ],
                    "validation": {
                        "cases": [
                            {
                                "type": "cavitation_lifecycle",
                                "min_formed_count": 2,
                                "min_collapse_count": 2,
                                "min_endpoint_formed_count": 1,
                                "min_node_formed_count": 1,
                                "min_node_collapse_count": 1,
                            },
                            {
                                "type": "mass_balance",
                                "max_global_residual_m3": 0.005,
                                "max_junction_residual_m3s": 1.0e-9,
                                "max_cavity_continuity_residual_m3": 1.0e-12,
                            },
                        ]
                    },
                    "output": {
                        "monitor_nodes": ["J", "N2"],
                        "monitor_links": ["L1", "L2"],
                        "timeseries_interval_s": 0.05,
                    },
                },
                Path(tmp),
            )
            cavitation_csv = Path(result["files"]["cavitation_csv"]).read_text(encoding="utf-8")

        self.assertGreater(result["cavitation_summary"]["endpoint_formed_count"], 0)
        self.assertGreater(result["cavitation_summary"]["endpoint_collapse_count"], 0)
        self.assertGreater(result["cavitation_summary"]["node_formed_count"], 0)
        self.assertGreater(result["cavitation_summary"]["node_collapse_count"], 0)
        self.assertLess(result["mass_balance_summary"]["max_junction_residual_m3s"], 1.0e-9)
        self.assertEqual(result["validation_summary"]["failed"], 0)
        self.assertIn("node_formed", cavitation_csv)
        self.assertIn("collapse_time_s", cavitation_csv)


if __name__ == "__main__":
    unittest.main()
