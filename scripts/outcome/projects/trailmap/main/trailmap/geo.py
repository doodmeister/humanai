from math import asin, cos, radians, sin, sqrt

from trailmap.route import Point

EARTH_M = 6_371_000


def distance_m(a: Point, b: Point) -> float:
    """Metres between two points along the surface."""
    dlat, dlon = radians(b.lat - a.lat), radians(b.lon - a.lon)
    h = sin(dlat / 2) ** 2 + cos(a.lat) * cos(b.lat) * sin(dlon / 2) ** 2
    return 2 * EARTH_M * asin(sqrt(h))
