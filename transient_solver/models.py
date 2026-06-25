from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


RHO_WATER = 1000.0
GRAVITY = 9.80665
ATM_PRESSURE_PA = 101325.0
DEFAULT_VAPOR_PRESSURE_PA = 2339.0


@dataclass
class TransientNode:
    id: str
    elevation_m: float = 0.0
    demand_m3s: float = 0.0
    fixed_head_m: Optional[float] = None
    tp_id: Optional[Any] = None
    name: Optional[str] = None


@dataclass
class TransientLink:
    id: str
    start_node: str
    end_node: str
    length_m: float
    diameter_m: float
    roughness_m: float = 1.0e-5
    friction_factor: float = 0.02
    wave_speed_mps: float = 1000.0
    initial_flow_m3s: float = 0.0
    initial_head_start_m: float = 0.0
    initial_head_end_m: float = 0.0
    kind: str = "pipe"
    tp_id: Optional[Any] = None
    name: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def area_m2(self) -> float:
        return 3.141592653589793 * self.diameter_m * self.diameter_m / 4.0


@dataclass
class TransientNetwork:
    nodes: Dict[str, TransientNode]
    links: Dict[str, TransientLink]
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TransientEvent:
    type: str
    target: str
    start_s: float = 0.0
    duration_s: float = 0.0
    final_factor: Optional[float] = None
    initial_factor: Optional[float] = None
    boundary: str = "auto"
    curve: Optional[List[Dict[str, float]]] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LinkRuntime:
    link: TransientLink
    segment_count: int
    dx_m: float
    effective_wave_speed_mps: float
    nominal_cfl: float
    b: float
    r: float
    h: List[float]
    q: List[float]
    q_left: List[float] = field(default_factory=list)
    q_right: List[float] = field(default_factory=list)
    cavity_volume_m3: List[float] = field(default_factory=list)
    cavity_active: List[bool] = field(default_factory=list)
