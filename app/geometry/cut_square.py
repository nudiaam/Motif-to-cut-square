"""Fixed-size physical cut-square geometry."""

from __future__ import annotations

from dataclasses import dataclass
from math import cos, sin, radians

from .coordinate_mapper import BED_HEIGHT_IN, BED_WIDTH_IN


CUT_SIZE_IN = 5.0


@dataclass(frozen=True, slots=True)
class CutSquare:
    x: float
    y: float
    width: float = CUT_SIZE_IN
    height: float = CUT_SIZE_IN

    angle_degrees: float = 0.

    @classmethod
    def centered_at(
        cls,
        center_x_in: float,
        center_y_in: float,
        width_in: float = CUT_SIZE_IN,
        height_in: float = CUT_SIZE_IN,
        angle_degrees: float = 0.,
    ) -> "CutSquare":
        if width_in <= 0 or height_in <= 0:
            raise ValueError("Cut dimensions must be positive")
        return cls(
            center_x_in - width_in / 2.0,
            center_y_in - height_in / 2.0,
            width_in,
            height_in,
            angle_degrees,
        )

    def corners(self):
        x, y, w, h = self.as_tuple()
        points = ((x,y),(x+w,y),(x+w,y+h),(x,y+h))
        if not self.angle_degrees:
            return points
        angle = radians(self.angle_degrees)
        c, s = cos(angle), sin(angle)
        cx, cy = x+w/2, y+h/2
        return tuple((cx+c*(px-cx)-s*(py-cy), cy+s*(px-cx)+c*(py-cy)) for px,py in points)

    def is_valid(
        self,
        bed_width_in: float = BED_WIDTH_IN,
        bed_height_in: float = BED_HEIGHT_IN,
        tolerance: float = 1e-9,
    ) -> bool:
        if self.angle_degrees:
            return all(-tolerance <= x <= bed_width_in+tolerance and
                       -tolerance <= y <= bed_height_in+tolerance for x,y in self.corners())
        return (
            self.x >= -tolerance
            and self.y >= -tolerance
            and self.x + self.width <= bed_width_in + tolerance
            and self.y + self.height <= bed_height_in + tolerance
        )

    def as_tuple(self) -> tuple[float, float, float, float]:
        return self.x, self.y, self.width, self.height
