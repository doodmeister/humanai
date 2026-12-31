from dataclasses import dataclass, field


@dataclass
class Point:
    lat: float
    lon: float


@dataclass
class Route:
    name: str
    region: str
    length_m: int
    climb_m: int
    points: list[Point] = field(default_factory=list)
