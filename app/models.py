"""Application data models independent of the user interface."""

from __future__ import annotations

from dataclasses import dataclass
from math import atan2, degrees, cos, sin, radians, hypot
from statistics import median

from app.geometry.coordinate_mapper import CoordinateMapper
from app.geometry.cut_square import CutSquare
from app.geometry.cut_region import CUT_REGION_CLEARANCE_IN, rectangle_inside_region, fit_center_in_region, projected_radius
from app.imaging.logical_layout import LogicalLayout


@dataclass(slots=True)
class Detection:
    id: int
    center_px: tuple[float, float]
    preferred_center_px: tuple[float, float]
    center_inches: tuple[float, float]
    bounding_box_px: tuple[int, int, int, int] | None
    score: float
    enabled: bool
    valid_cut: bool
    overlaps_cut: bool = False
    manual: bool = False
    cut_width_inches: float = 5.0
    cut_height_inches: float = 5.0
    original_center_px: tuple[float, float] | None = None
    layout_anchor_px: tuple[float, float] | None = None
    layout_cell: tuple[int, int] | None = None  # column, row in the fitted grid
    inferred: bool = False  # Automatic grid cell with no detector evidence
    artwork_clipped: bool = False
    layout_observation_px: tuple[float, float] | None = None
    review_reasons: tuple[str, ...] = ()
    source_incomplete: bool = False
    cut_region_px: tuple[tuple[float, float], ...] | None = None
    cut_region_required: bool = False
    auto_blocked: bool = False
    cut_region_uncertainty_px: float = 0.
    artwork_extent_uncertain: bool = False
    artwork_support_boxes_px: tuple[tuple[int,int,int,int], ...] = ()

    angle_degrees: float = 0.
    print_boundary_review: str = ""

    @classmethod
    def from_pixel_center(
        cls,
        detection_id: int,
        center_px: tuple[float, float],
        mapper: CoordinateMapper,
        bounding_box_px: tuple[int, int, int, int] | None = None,
        score: float = 1.0,
        enabled: bool = True,
        manual: bool = False,
        cut_width_inches: float = 5.0,
        cut_height_inches: float = 5.0,
        layout_observation_px: tuple[float, float] | None = None,
        review_reasons: tuple[str, ...] = (),
        source_incomplete: bool = False,
        cut_region_uncertainty_px: float = 0.,
        artwork_extent_uncertain: bool = False,
        artwork_support_boxes_px: tuple[tuple[int,int,int,int], ...] = (),
    ) -> "Detection":
        center_inches = mapper.pixel_to_inches(*center_px)
        square = CutSquare.centered_at(
            *center_inches, cut_width_inches, cut_height_inches
        )
        detection = cls(
            id=detection_id,
            center_px=(float(center_px[0]), float(center_px[1])),
            preferred_center_px=(float(center_px[0]), float(center_px[1])),
            center_inches=center_inches,
            bounding_box_px=bounding_box_px,
            score=float(max(0.0, min(1.0, score))),
            enabled=enabled,
            valid_cut=square.is_valid(mapper.bed_width_in, mapper.bed_height_in),
            manual=manual,
            cut_width_inches=cut_width_inches,
            cut_height_inches=cut_height_inches,
            original_center_px=(float(center_px[0]), float(center_px[1])),
            layout_observation_px=(
                tuple(float(value) for value in layout_observation_px)
                if layout_observation_px is not None else None
            ),
            review_reasons=tuple(dict.fromkeys((*review_reasons,
                *(('Artwork outline is uncertain; check faint details and background',)
                  if artwork_extent_uncertain else ())))),
            source_incomplete=source_incomplete,
            cut_region_uncertainty_px=cut_region_uncertainty_px,
            artwork_extent_uncertain=artwork_extent_uncertain,
            artwork_support_boxes_px=artwork_support_boxes_px,
        )
        detection._update_validity(mapper)
        return detection

    @property
    def square_inches(self) -> CutSquare:
        return CutSquare.centered_at(
            *self.center_inches, self.cut_width_inches, self.cut_height_inches, self.angle_degrees
        )

    @property
    def exportable(self) -> bool:
        """Whether this cut is enabled, inside the bed, and collision-free."""
        return self.enabled and self.valid_cut and not self.overlaps_cut

    def artwork_center_px(self) -> tuple[float, float]:
        """Return the centre of the complete detected artwork extent.

        The detector's robust centre is useful for identifying a motif, but it
        intentionally trims thin extremes.  A cut must instead account for the
        complete bounding box so details such as flags or antennae are not
        clipped. Manually placed or moved cuts retain their explicitly chosen
        centre; any original artwork extent remains available for validation.
        """
        if self.manual or self.bounding_box_px is None:
            return self.preferred_center_px
        x, y, width, height = self.bounding_box_px
        return x + width / 2.0, y + height / 2.0

    def cut_anchor_px(self) -> tuple[float, float]:
        """Use the exact lattice position when this cut belongs to the grid."""
        if self.grid_positioned:
            return self.layout_anchor_px
        return self.artwork_center_px()

    @property
    def grid_positioned(self) -> bool:
        return self.layout_anchor_px is not None and not self.manual

    @property
    def preserves_layout_position(self) -> bool:
        """Grid positions and explicit manual overrides never enter packing."""
        return self.grid_positioned or (self.manual and self.layout_cell is not None)

    def place_on_grid(
        self, position: tuple[float, float], cell: tuple[int, int], mapper: CoordinateMapper,
    ) -> None:
        """Assign the exact shared geometry, retaining all original evidence."""
        self.layout_anchor_px = position
        self.layout_cell = cell
        self.center_px = position
        self.center_inches = mapper.pixel_to_inches(*position)
        self._update_validity(mapper)

    def contains_artwork(
        self, mapper: CoordinateMapper, tolerance: float = 1e-9
    ) -> bool:
        """Whether this cut contains the complete detected artwork bounds."""
        if self.bounding_box_px is None:
            return True
        artwork_x, artwork_y, artwork_width, artwork_height = (
            mapper.pixel_rect_to_inches(self.bounding_box_px)
        )
        artwork_right = artwork_x + artwork_width
        artwork_bottom = artwork_y + artwork_height
        square = self.square_inches
        if self.angle_degrees:
            return rectangle_inside_region((artwork_x+artwork_width/2, artwork_y+artwork_height/2),
                                           (artwork_width,artwork_height), square.corners(), -tolerance)
        return (
            square.x <= artwork_x + tolerance
            and square.y <= artwork_y + tolerance
            and square.x + square.width >= artwork_right - tolerance
            and square.y + square.height >= artwork_bottom - tolerance
        )

    def artwork_fits_cut(
        self, mapper: CoordinateMapper, tolerance: float = 1e-9
    ) -> bool:
        """Whether some placement can contain this artwork at the cut size."""
        boxes=self.supported_artwork_boxes()
        if not boxes:
            return True
        if self.angle_degrees:
            angle = radians(self.angle_degrees)
            c, s = cos(angle), sin(angle)
            points = []
            for box in boxes:
                x,y,w,h = mapper.pixel_rect_to_inches(box)
                points.extend((c*u+s*v, -s*u+c*v) for u,v in
                              ((x,y),(x+w,y),(x+w,y+h),(x,y+h)))
            us,vs = zip(*points)
            return (max(us)-min(us) <= self.cut_width_inches+tolerance
                    and max(vs)-min(vs) <= self.cut_height_inches+tolerance)
        x0=min(b[0] for b in boxes);y0=min(b[1] for b in boxes)
        x1=max(b[0]+b[2] for b in boxes);y1=max(b[1]+b[3] for b in boxes)
        _x,_y,artwork_width,artwork_height=mapper.pixel_rect_to_inches((x0,y0,x1-x0,y1-y0))
        return (
            artwork_width <= self.cut_width_inches + tolerance
            and artwork_height <= self.cut_height_inches + tolerance
        )

    def supported_artwork_boxes(self):
        """Keep proven ink separate from a conservative, uncertain outline."""
        if self.artwork_support_boxes_px or self.artwork_extent_uncertain:
            return self.artwork_support_boxes_px
        return (self.bounding_box_px,) if self.bounding_box_px is not None else ()

    def contains_supported_artwork(self,mapper,tolerance=1e-9):
        square=self.square_inches
        for box in self.supported_artwork_boxes():
            x,y,w,h=mapper.pixel_rect_to_inches(box)
            if self.angle_degrees:
                if not rectangle_inside_region((x+w/2,y+h/2),(w,h),square.corners(),-tolerance):
                    return False
                continue
            if not (square.x<=x+tolerance and square.y<=y+tolerance and
                    square.x+square.width>=x+w-tolerance and square.y+square.height>=y+h-tolerance):
                return False
        return True

    def has_feasible_placement(
        self, mapper: CoordinateMapper, tolerance: float = 1e-9
    ) -> bool:
        """Whether both cut and artwork can fit somewhere on the configured bed."""
        return (
            self.cut_width_inches <= mapper.bed_width_in + tolerance
            and self.cut_height_inches <= mapper.bed_height_in + tolerance
            and self.artwork_fits_cut(mapper, tolerance)
        )

    def set_cut_size(
        self, width_inches: float, height_inches: float, mapper: CoordinateMapper
    ) -> None:
        self.cut_width_inches = float(width_inches)
        self.cut_height_inches = float(height_inches)
        self._update_validity(mapper)

    def recalculate_for_mapper(self, mapper: CoordinateMapper) -> None:
        self.center_inches = mapper.pixel_to_inches(*self.center_px)
        self._update_validity(mapper)

    def move_to_pixel(
        self, center_px: tuple[float, float], mapper: CoordinateMapper
    ) -> None:
        clamped_x = min(max(float(center_px[0]), 0.0), float(mapper.image_width_px))
        clamped_y = min(max(float(center_px[1]), 0.0), float(mapper.image_height_px))
        requested = mapper.pixel_to_inches(clamped_x, clamped_y)
        target = self._contained_panel_center(requested, mapper)
        self.center_px = ((clamped_x, clamped_y) if target == requested
                          else mapper.inches_to_pixel(*target))
        self.preferred_center_px = self.center_px
        self.center_inches = target
        self.manual = True
        self.layout_anchor_px = None
        self._update_validity(mapper)

    def move_to_inches(
        self,
        center_inches: tuple[float, float],
        mapper: CoordinateMapper,
        preserve_preferred_center: bool = False,
    ) -> None:
        """Move a cut in bed coordinates and keep its image coordinates in sync."""
        self.center_inches = self._contained_panel_center(center_inches, mapper)
        self.center_px = mapper.inches_to_pixel(*self.center_inches)
        if not preserve_preferred_center:
            self.preferred_center_px = self.center_px
            self.manual = True
            self.layout_anchor_px = None
        self._update_validity(mapper)

    def _contained_panel_center(self, target, mapper):
        """Constrain movement to the assigned cell without resizing the cut.

        An infeasible size retains its geometry with a red warning. Inclusion
        remains the operator's choice; dimensions never silently shrink.
        """
        if self.cut_region_px is None:
            return float(target[0]), float(target[1])
        polygon = tuple(mapper.pixel_to_inches(*p) for p in self.cut_region_px)
        hw, hh = self.cut_width_inches / 2, self.cut_height_inches / 2
        rx = projected_radius(1,0,hw,hh,self.angle_degrees)
        ry = projected_radius(0,1,hw,hh,self.angle_degrees)
        fitted = fit_center_in_region(target, (2 * hw, 2 * hh), polygon,
                                     self.required_panel_clearance_inches(mapper),
                                     (rx, ry, mapper.bed_width_in-rx, mapper.bed_height_in-ry), self.angle_degrees)
        return fitted if fitted is not None else (float(target[0]), float(target[1]))

    def _update_validity(self, mapper: CoordinateMapper) -> None:
        self.artwork_clipped = not self.contains_supported_artwork(mapper)
        self.valid_cut = self.square_inches.is_valid(
            mapper.bed_width_in, mapper.bed_height_in
        ) and (self.preserves_layout_position or not self.confirmed_artwork_clipped) and not self.cut_block_reason(mapper)

    @property
    def confirmed_artwork_clipped(self) -> bool:
        """Agreement on some ink does not resolve an explicitly uncertain outline."""
        return self.artwork_clipped and not self.artwork_extent_uncertain

    def cut_warning_reason(self, mapper: CoordinateMapper) -> str | None:
        """Describe current geometry/source issues without blocking a cut."""
        if self.source_incomplete:
            return "Incomplete source image — load a photo showing the whole composition"
        if not self.square_inches.is_valid(mapper.bed_width_in, mapper.bed_height_in):
            return "Cut extends outside the bed"
        for box in (() if self.artwork_extent_uncertain else self.supported_artwork_boxes()):
            x, y, w, h = mapper.pixel_rect_to_inches(box)
            if x < -1e-9 or y < -1e-9 or x+w > mapper.bed_width_in+1e-9 or y+h > mapper.bed_height_in+1e-9:
                return "Artwork extends outside the bed"
        panel_reason = self.confirmed_panel_boundary_reason(mapper)
        if panel_reason:
            return panel_reason
        if self.confirmed_artwork_clipped:
            return "Cut does not contain the whole artwork — review cut size and position"
        return None

    def cut_block_reason(self, mapper: CoordinateMapper) -> str | None:
        """Legacy name for a geometry warning; it never blocks export."""
        return self.cut_warning_reason(mapper)

    def cut_hard_block_reason(self, mapper: CoordinateMapper) -> None:
        """Compatibility with older callers: cuts have warnings, never blocks."""
        return None

    def panel_boundary_reason(self, mapper: CoordinateMapper) -> str | None:
        if self.cut_region_px is not None:
            polygon = tuple(mapper.pixel_to_inches(*p) for p in self.cut_region_px)
            size = (self.cut_width_inches,self.cut_height_inches)
            if not rectangle_inside_region(self.center_inches,size,polygon,0.,self.angle_degrees):
                return "Cut crosses its panel boundary — move it inside, or reduce the cut size / verify image scale and panel guides"
        return None

    def panel_boundary_review_reason(self,mapper):
        """A measured-border error band is uncertainty, not a proven crossing."""
        if self.print_boundary_review:
            return self.print_boundary_review
        if self.cut_region_px is None or self.confirmed_panel_boundary_reason(mapper):
            return None
        if self.panel_boundary_reason(mapper):
            return 'Possible section crossing: the cut is within the guide measurement uncertainty; verify this boundary'
        polygon=tuple(mapper.pixel_to_inches(*p) for p in self.cut_region_px)
        if not rectangle_inside_region(self.center_inches,
                (self.cut_width_inches,self.cut_height_inches),polygon,
                self.required_panel_clearance_inches(mapper),self.angle_degrees):
            return 'Panel boundary needs review near this cut; verify the guides and image scale'
        return None

    def confirmed_panel_boundary_reason(self,mapper):
        reason=self.panel_boundary_reason(mapper)
        if reason and self.cut_region_uncertainty_px>0:
            polygon=tuple(mapper.pixel_to_inches(*p) for p in self.cut_region_px)
            if rectangle_inside_region(self.center_inches,
                    (self.cut_width_inches,self.cut_height_inches),polygon,
                    -self.required_panel_clearance_inches(mapper),self.angle_degrees):
                return None
        return reason

    def review_reasons_for(self,mapper=None):
        reasons=list(self.review_reasons)
        if self.artwork_extent_uncertain:
            reasons.append('Artwork outline is uncertain; check faint details and background')
        if mapper is not None:
            edge=self.artwork_edge_review_reason(mapper)
            if edge:reasons.append(edge)
            border=self.panel_boundary_review_reason(mapper)
            if border:reasons.append(border)
        if self.cut_region_required and self.cut_region_px is None:
            reasons.append('Panel assignment is uncertain; check the section guides before cutting')
        return tuple(dict.fromkeys(reasons))

    def artwork_edge_review_reason(self,mapper):
        if self.artwork_extent_uncertain and not self.contains_supported_artwork(mapper):
            return 'Possible artwork clipping: the estimated outline extends beyond the cut; inspect the figure and accessories'
        if (self.artwork_support_boxes_px and not self.contains_artwork(mapper)
                and self.contains_supported_artwork(mapper)):
            return 'Cut is close to an uncertain artwork edge; inspect the full figure and accessories'
        return None

    def required_panel_clearance_inches(self, mapper):
        """Respect the measurement error of automatically detected borders.

        Confirmed guides have zero uncertainty and permit an exact full fit.
        """
        return max(self.cut_region_uncertainty_px/mapper.px_per_inch_x,
                   self.cut_region_uncertainty_px/mapper.px_per_inch_y)

    def region_clearance_inches(self,mapper):
        return max(CUT_REGION_CLEARANCE_IN,self.cut_region_uncertainty_px/mapper.px_per_inch_x,
                   self.cut_region_uncertainty_px/mapper.px_per_inch_y)


def recalculate_cut_overlaps(
    detections: list[Detection], tolerance: float = 1e-9
) -> None:
    """Mark enabled cut rectangles that touch or overlap one another."""
    for detection in detections:
        detection.overlaps_cut = False

    enabled = [(d, d.square_inches) for d in detections if d.enabled]
    for index, (first, first_square) in enumerate(enabled):
        for second, second_square in enabled[index + 1 :]:
            if _cut_rectangles_collide(first_square,second_square,tolerance):
                first.overlaps_cut = True
                second.overlaps_cut = True


def resolve_cut_overlaps(
    detections: list[Detection],
    mapper: CoordinateMapper,
    clearance_inches: float = 0.01,
    target_centres_inches: dict[int, tuple[float, float]] | None = None,
) -> tuple[list[int], list[int]]:
    """Separate collisions while keeping every cut close to its visual centre.

    Each detection retains a preferred image centre. Colliding pairs share the
    minimum separation movement whenever possible, avoiding the arbitrary result
    of pinning one cut and moving the other by the entire overlap. Collision-free
    cuts remain fixed. Sizes and enabled states are never changed.
    """
    recalculate_cut_overlaps(detections)
    conflicting = [
        detection
        for detection in detections
        if detection.enabled
        and detection.has_feasible_placement(mapper)
        and detection.overlaps_cut
        and not detection.preserves_layout_position
    ]
    if not conflicting:
        return [], [d.id for d in detections if d.enabled and d.overlaps_cut]

    movable_ids = {detection.id for detection in conflicting}
    original_centres = {
        detection.id: detection.center_inches for detection in conflicting
    }
    preferred_centres: dict[int, tuple[float, float]] = {}
    for detection in conflicting:
        preferred = (
            target_centres_inches[detection.id]
            if target_centres_inches is not None
            and detection.id in target_centres_inches
            else mapper.pixel_to_inches(
                *(detection.layout_anchor_px or detection.preferred_center_px)
            )
        )
        preferred = _clamp_center_to_bed(preferred, detection, mapper)
        preferred_centres[detection.id] = preferred
        detection.move_to_inches(
            preferred, mapper, preserve_preferred_center=True
        )

    # Invalid or oversized enabled cuts remain fixed obstacles. Feasible cuts
    # may move around them, and unresolved conflicts stay explicit for review.
    active = [detection for detection in detections if detection.enabled]
    maximum_passes = max(100, len(active) * len(active) * 20)
    seen_states: set[tuple[tuple[int, float, float], ...]] = set()
    best_conflict_count = len(active) + 1
    passes_without_improvement = 0
    for _pass in range(maximum_passes):
        state = tuple(
            (
                detection.id,
                round(detection.center_inches[0], 7),
                round(detection.center_inches[1], 7),
            )
            for detection in active
        )
        if state in seen_states:
            break
        seen_states.add(state)
        changed = False
        for index, first in enumerate(active):
            for second in active[index + 1 :]:
                if (
                    first.id not in movable_ids
                    and second.id not in movable_ids
                ):
                    continue
                if not _cut_rectangles_collide(
                    first.square_inches, second.square_inches
                ):
                    continue
                plans = [
                    plan
                    for axis in (0, 1)
                    if (
                        plan := _axis_separation_plan(
                            first,
                            second,
                            axis,
                            movable_ids,
                            preferred_centres,
                            mapper,
                            clearance_inches,
                        )
                    )
                    is not None
                ]
                if not plans:
                    continue
                _cost, first_center, second_center = min(
                    plans, key=lambda plan: plan[0]
                )
                if first_center != first.center_inches:
                    first.move_to_inches(
                        first_center, mapper, preserve_preferred_center=True
                    )
                    changed = True
                if second_center != second.center_inches:
                    second.move_to_inches(
                        second_center, mapper, preserve_preferred_center=True
                    )
                    changed = True
        recalculate_cut_overlaps(detections)
        if not any(
            detection.overlaps_cut and detection.id in movable_ids
            for detection in detections
        ):
            break
        if not changed:
            break
        conflict_count = sum(
            detection.overlaps_cut and detection.id in movable_ids
            for detection in detections
        )
        if conflict_count < best_conflict_count:
            best_conflict_count = conflict_count
            passes_without_improvement = 0
        else:
            passes_without_improvement += 1
            if passes_without_improvement >= max(12, len(active) * 2):
                break

    recalculate_cut_overlaps(detections)
    moved_ids = [
        detection.id
        for detection in conflicting
        if _distance_squared(
            detection.center_inches, original_centres[detection.id]
        )
        > 1e-12
    ]
    unresolved_ids = [
        detection.id
        for detection in detections
        if detection.enabled and detection.overlaps_cut
    ]
    return moved_ids, unresolved_ids


def center_cuts_on_visual_anchors(
    detections: list[Detection],
    mapper: CoordinateMapper,
) -> tuple[list[int], list[int]]:
    """Retain exact grid positions and centre remaining individual cuts.

    Grid centres and their manual overrides never enter containment clamping
    or the packing solver. Unassigned cuts keep the existing artwork-centred
    behaviour, with grid cuts acting as fixed obstacles.
    """
    active = [detection for detection in detections if detection.enabled]
    original_centers = {
        detection.id: detection.center_inches for detection in active
    }
    visual_centres: dict[int, tuple[float, float]] = {}
    for detection in active:
        if detection.manual and detection.layout_cell is not None:
            visual_centres[detection.id] = detection.center_inches
            continue
        visual_center = mapper.pixel_to_inches(*detection.cut_anchor_px())
        if detection.grid_positioned:
            visual_centres[detection.id] = visual_center
            detection.place_on_grid(detection.layout_anchor_px, detection.layout_cell, mapper)
            continue
        visual_center = _clamp_center_to_bed(visual_center, detection, mapper)
        visual_centres[detection.id] = visual_center
        detection.move_to_inches(
            visual_center,
            mapper,
            preserve_preferred_center=True,
        )

    recalculate_cut_overlaps(detections)
    if any(detection.enabled and detection.overlaps_cut for detection in detections):
        # Exact independent centring can recreate collisions. Resolve those
        # conflicts toward the artwork centres as a single constrained layout,
        # so the final result is as centred as possible without undoing step 2.
        resolve_cut_overlaps(
            detections,
            mapper,
            target_centres_inches=visual_centres,
        )
        recalculate_cut_overlaps(detections)
        if any(
            detection.enabled and detection.overlaps_cut
            for detection in detections
        ):
            # The generic pairwise solver can reach a local packing dead-end in
            # a dense grid. The incoming step-2 layout is a known collision-free
            # fallback; restore it, then move each cut monotonically toward its
            # artwork target without ever crossing another cut.
            for detection in active:
                if detection.preserves_layout_position:
                    continue
                detection.move_to_inches(
                    original_centers[detection.id],
                    mapper,
                    preserve_preferred_center=True,
                )
            recalculate_cut_overlaps(detections)
            if not any(
                detection.enabled and detection.overlaps_cut
                for detection in detections
            ):
                _move_toward_targets_without_collisions(
                    detections, mapper, visual_centres
                )
                recalculate_cut_overlaps(detections)
    moved_ids = [
        detection.id
        for detection in active
        if _distance_squared(
            detection.center_inches, original_centers[detection.id]
        )
        > 1e-12
    ]
    problem_ids = [detection.id for detection in active if not detection.exportable]
    return moved_ids, problem_ids


def apply_logical_layout(
    detections: list[Detection], mapper: CoordinateMapper, layout: LogicalLayout,
) -> tuple[list[int], list[int]]:
    """Use the measured cell centre, independent of artwork and cut size.

    An infeasible size is a warning, never a reason to translate the grid or
    pull an individual cut towards another section's background.
    """
    if not layout.reliable:
        return [], []
    matches = {match.detection_id: match for match in layout.matches}
    moved = []
    angle = 0.
    if layout.source == 'verified_print':
        horizontal, vertical = [], []
        for poly in layout.cell_regions_px:
            a,b,_,d = [mapper.pixel_to_inches(*point) for point in poly]
            horizontal.append(degrees(atan2(b[1]-a[1], b[0]-a[0])))
            vertical.append(degrees(atan2(a[0]-d[0], d[1]-a[1])))
        angle = (median(horizontal)+median(vertical))/2
    active = [item for item in detections if item.enabled or item.auto_blocked]
    for detection in active:
        match = matches.get(detection.id)
        if not detection.manual:
            detection.angle_degrees = angle if match and match.status == 'matched' else 0.
        detection.cut_region_required = True
        detection.print_boundary_review = ""
        if match is not None and match.status == "matched" and match.column is not None and match.row is not None:
            detection.print_boundary_review = layout.boundary_review(match.column, match.row)
            detection.cut_region_px = layout.cell_polygon(match.column,match.row)
            detection.recalculate_for_mapper(mapper)
        elif detection.manual:
            if detection.layout_cell is not None:
                col,row = detection.layout_cell
            else:
                c,r = layout.coordinates(*detection.center_px)
                col,row = int(c+.5) if c >= -.5 else -1,int(r+.5) if r >= -.5 else -1
            detection.cut_region_px = (layout.cell_polygon(col,row)
                if 0 <= col < layout.columns and 0 <= row < layout.rows else None)
            if detection.cut_region_px is not None:
                detection.print_boundary_review = layout.boundary_review(col, row)
            detection.recalculate_for_mapper(mapper)
        else:
            detection.cut_region_px = None
            detection.recalculate_for_mapper(mapper)
        if detection.manual or match is None or match.status != "matched":
            continue
        if match.column is None or match.row is None:
            continue
        original = detection.center_inches
        position = layout.position(match.column,match.row)
        detection.place_on_grid(position,
                                (match.column, match.row), mapper)
        if _distance_squared(original, detection.center_inches) > 1e-12:
            moved.append(detection.id)
    recalculate_cut_overlaps(detections)
    return moved, [d.id for d in active if not d.exportable]


def _move_toward_targets_without_collisions(
    detections: list[Detection],
    mapper: CoordinateMapper,
    targets: dict[int, tuple[float, float]],
) -> None:
    """Improve a safe layout monotonically without ever creating a collision."""
    active = [detection for detection in detections if detection.enabled]
    for pass_index in range(6):
        changed = False
        ordered = sorted(
            active,
            key=lambda item: _distance_squared(
                item.center_inches, targets[item.id]
            ),
            reverse=pass_index % 2 == 0,
        )
        for detection in ordered:
            if detection.preserves_layout_position:
                continue
            start = detection.center_inches
            target = _clamp_center_to_bed(
                targets[detection.id], detection, mapper
            )
            if _distance_squared(start, target) <= 1e-12:
                continue
            detection.move_to_inches(
                target, mapper, preserve_preferred_center=True
            )
            if not _detection_collides(detection, active):
                changed = True
                continue
            detection.move_to_inches(
                start, mapper, preserve_preferred_center=True
            )
            lower, upper = 0.0, 1.0
            for _iteration in range(42):
                fraction = (lower + upper) / 2.0
                trial = (
                    start[0] + (target[0] - start[0]) * fraction,
                    start[1] + (target[1] - start[1]) * fraction,
                )
                detection.move_to_inches(
                    trial, mapper, preserve_preferred_center=True
                )
                if _detection_collides(detection, active):
                    upper = fraction
                else:
                    lower = fraction
            safe_fraction = max(0.0, lower - 1e-8)
            safe = (
                start[0] + (target[0] - start[0]) * safe_fraction,
                start[1] + (target[1] - start[1]) * safe_fraction,
            )
            detection.move_to_inches(
                safe, mapper, preserve_preferred_center=True
            )
            changed = changed or safe_fraction > 1e-7
        if not changed:
            break


def _detection_collides(
    detection: Detection, active: list[Detection]
) -> bool:
    return any(
        other.id != detection.id
        and _cut_rectangles_collide(
            detection.square_inches, other.square_inches
        )
        for other in active
    )


def _axis_separation_plan(
    first: Detection,
    second: Detection,
    axis: int,
    movable_ids: set[int],
    preferred_centres: dict[int, tuple[float, float]],
    mapper: CoordinateMapper,
    clearance_inches: float,
) -> tuple[
    float, tuple[float, float], tuple[float, float]
] | None:
    """Find the lowest-anchor-error separation plan along one axis."""
    first_center = first.center_inches
    second_center = second.center_inches
    first_half = projected_radius(axis==0, axis==1, first.cut_width_inches/2,
                                  first.cut_height_inches/2, first.angle_degrees)
    second_half = projected_radius(axis==0, axis==1, second.cut_width_inches/2,
                                   second.cut_height_inches/2, second.angle_degrees)
    distance = second_center[axis] - first_center[axis]
    natural_direction = 1.0 if distance >= 0.0 else -1.0
    if abs(distance) <= 1e-12:
        preferred_delta = (
            preferred_centres.get(second.id, second_center)[axis]
            - preferred_centres.get(first.id, first_center)[axis]
        )
        if abs(preferred_delta) > 1e-12:
            natural_direction = 1.0 if preferred_delta > 0.0 else -1.0
        else:
            natural_direction = 1.0 if second.id > first.id else -1.0

    plans = []
    for direction in (natural_direction, -natural_direction):
        current_signed_distance = direction * distance
        required = (
            first_half
            + second_half
            + clearance_inches
            - current_signed_distance
        )
        if required <= 0.0:
            continue
        first_direction = -direction
        second_direction = direction
        first_available = (
            _available_axis_movement(first, axis, first_direction, mapper)
            if first.id in movable_ids
            else 0.0
        )
        second_available = (
            _available_axis_movement(second, axis, second_direction, mapper)
            if second.id in movable_ids
            else 0.0
        )
        split = _minimum_squared_split(
            required, first_available, second_available
        )
        if split is None:
            continue
        first_movement, second_movement = split
        new_first = list(first_center)
        new_second = list(second_center)
        new_first[axis] += first_direction * first_movement
        new_second[axis] += second_direction * second_movement
        first_result = (new_first[0], new_first[1])
        second_result = (new_second[0], new_second[1])
        anchor_cost = 0.0
        if first.id in movable_ids:
            anchor_cost += _distance_squared(
                first_result, preferred_centres[first.id]
            )
        if second.id in movable_ids:
            anchor_cost += _distance_squared(
                second_result, preferred_centres[second.id]
            )
        plans.append((anchor_cost, first_result, second_result))
    return min(plans, key=lambda plan: plan[0]) if plans else None


def _minimum_squared_split(
    required: float, first_available: float, second_available: float
) -> tuple[float, float] | None:
    """Split movement as evenly as bounds allow to minimise squared distance."""
    if first_available + second_available + 1e-12 < required:
        return None
    first = min(required / 2.0, first_available)
    second = min(required / 2.0, second_available)
    remaining = max(0.0, required - first - second)
    if remaining:
        first_extra = min(remaining, first_available - first)
        first += first_extra
        remaining -= first_extra
    if remaining:
        second_extra = min(remaining, second_available - second)
        second += second_extra
        remaining -= second_extra
    return (first, second) if remaining <= 1e-9 else None


def _available_axis_movement(
    detection: Detection,
    axis: int,
    direction: float,
    mapper: CoordinateMapper,
) -> float:
    lower, upper = _allowed_center_interval(detection, axis, mapper)
    position = detection.center_inches[axis]
    return (
        max(0.0, upper - position)
        if direction > 0.0
        else max(0.0, position - lower)
    )


def _clamp_center_to_bed(
    center: tuple[float, float],
    detection: Detection,
    mapper: CoordinateMapper,
) -> tuple[float, float]:
    x_lower, x_upper = _allowed_center_interval(detection, 0, mapper)
    y_lower, y_upper = _allowed_center_interval(detection, 1, mapper)
    return (
        min(max(center[0], x_lower), x_upper),
        min(max(center[1], y_lower), y_upper),
    )


def _allowed_center_interval(
    detection: Detection,
    axis: int,
    mapper: CoordinateMapper,
) -> tuple[float, float]:
    """Return cut-centre bounds that keep both cut and artwork contained.

    When the artwork is larger than the configured cut, full containment is
    impossible.  In that case the interval collapses to the geometric midpoint,
    producing an even and explicit crop instead of hiding one extreme.
    """
    half_size = (
        detection.cut_width_inches / 2.0
        if axis == 0
        else detection.cut_height_inches / 2.0
    )
    bed_size = mapper.bed_width_in if axis == 0 else mapper.bed_height_in
    bed_lower = half_size
    bed_upper = bed_size - half_size
    if detection.bounding_box_px is None:
        return bed_lower, bed_upper

    x, y, width, height = mapper.pixel_rect_to_inches(
        detection.bounding_box_px
    )
    artwork_lower = x if axis == 0 else y
    artwork_size = width if axis == 0 else height
    artwork_upper = artwork_lower + artwork_size
    lower = max(bed_lower, artwork_upper - half_size)
    upper = min(bed_upper, artwork_lower + half_size)
    if lower <= upper + 1e-9:
        midpoint = (lower + upper) / 2.0
        return min(lower, midpoint), max(upper, midpoint)

    midpoint = min(
        max(artwork_lower + artwork_size / 2.0, bed_lower), bed_upper
    )
    return midpoint, midpoint


def _distance_squared(
    first: tuple[float, float], second: tuple[float, float]
) -> float:
    return (first[0] - second[0]) ** 2 + (first[1] - second[1]) ** 2


def _cut_rectangles_collide(
    first: CutSquare, second: CutSquare, tolerance: float = 1e-9
) -> bool:
    """Return true when two cuts overlap or touch, matching export validation."""
    if first.angle_degrees or second.angle_degrees:
        dx = second.x+second.width/2-first.x-first.width/2
        dy = second.y+second.height/2-first.y-first.height/2
        # A circumscribed circle cheaply rejects non-neighbours before SAT.
        radius = (hypot(first.width,first.height)+hypot(second.width,second.height))/2
        if dx*dx+dy*dy > (radius+2*tolerance)**2:
            return False
        for angle in (first.angle_degrees,second.angle_degrees):
            c,s = cos(radians(angle)),sin(radians(angle))
            for nx,ny in ((c,s),(-s,c)):
                extent = sum(projected_radius(nx,ny,cut.width/2,cut.height/2,cut.angle_degrees)
                             for cut in (first,second))
                if abs(dx*nx+dy*ny)>extent+tolerance:
                    return False
        return True
    return not (
        first.x + first.width < second.x - tolerance
        or second.x + second.width < first.x - tolerance
        or first.y + first.height < second.y - tolerance
        or second.y + second.height < first.y - tolerance
    )
