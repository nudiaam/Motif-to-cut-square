"""Automatic recovery for merged artwork or fragmented patterned panels."""
from dataclasses import asdict, replace

import cv2 as cv
import numpy as np

from .colour_divisions import detect_colour_divisions
from .detector import DETECTOR_REVISION, MotifDetector
from .logical_layout import LayoutObservation, layout_from_panel_grid
from .run_diagnostics import result_identity, run_identity


class _NoRegistration(Exception):
    """No registered fabric to re-examine at the detector's working resolution."""


class _RegisteredContrast(MotifDetector):
    """Keep normal reference masking and postprocessing, also check original contrast."""
    accepted = False
    mask = None

    registered = None
    confirm_only = False

    def _reference_evidence(self, image_bgr, identity):
        if self.registered and self.registered.get("key") == identity["input_sha256"]:
            evidence = self.registered["evidence"]
        else:
            self.registered = None
            evidence = super()._reference_evidence(image_bgr, identity)
        self.mask = evidence.mask
        if self.mask is None:
            raise _NoRegistration
        return evidence

    def _registered_layout(self, image, settings, mask):
        if self.registered and "raw" in self.registered:
            raw = self.registered["raw"]
            self._plans.extend(self.registered["plans"])
            self._grid_notes.extend(self.registered["notes"])
            self._ambiguous_grids.extend(self.registered["ambiguous"])
        else:
            raw = super()._registered_layout(image, settings, mask)
        self._progress("Comparing artwork against the registered fabric")
        result, self.accepted = self._coordinate_appearance(image, settings, raw, mask)
        return result


def _assignments(result):
    observations = []
    for i, candidate in enumerate(result.candidates):
        x, y, bw, bh = candidate.bounding_box_px
        observations.append(LayoutObservation(i, (x+bw/2, y+bh/2), candidate.bounding_box_px,
                                              candidate.layout_center_px))
    return layout_from_panel_grid(observations, result.panel_grid)


def _supported(result, shape, mask):
    """Veto incomplete grids, cropped cells and edges predominantly over the bed."""
    h, w = shape[:2]
    grid = result.panel_grid
    if (grid is None or grid.confidence < .78 or len(result.candidates) != grid.columns*grid.rows
            or any(c.source_incomplete for c in result.candidates)):
        return False
    layout = _assignments(result)
    if layout.missing or any(m.status != "matched" for m in layout.matches):
        return False
    cells = np.array([layout.cell_polygon(col, row) for row in range(grid.rows)
                      for col in range(grid.columns)], dtype=float)
    if not np.isfinite(cells).all() or np.any(cells < 0) or np.any(cells > (w, h)):
        return False
    if mask is None:
        return True
    outside = cv.distanceTransform(255-mask, cv.DIST_L2, cv.DIST_MASK_PRECISE)
    cells *= (mask.shape[1]/w, mask.shape[0]/h)
    sides = np.linspace(cells, np.roll(cells, -1, axis=1), 21, axis=2)
    distances = cv.remap(outside, sides.reshape(-1, 21, 2).astype("float32"), None,
                         cv.INTER_LINEAR, borderMode=cv.BORDER_REPLICATE)
    return not np.any((distances > 3).mean(axis=1) > .60)


def _merged(current, shape):
    """A small reference fit can group multiple pictures into one large cell."""
    grid = current.panel_grid
    if grid is None:
        return len(current.candidates) <= 4
    h, w = shape[:2]
    pitch_x = np.median(np.diff(grid.x_lines_px))
    pitch_y = np.median(np.diff(grid.y_lines_px))
    return (grid.source == "reference" and min(grid.columns, grid.rows) <= 2
            and (grid.x_lines_px[0] < 0 or grid.x_lines_px[-1] > w
                 or grid.y_lines_px[0] < 0 or grid.y_lines_px[-1] > h
                 or max(pitch_x, pitch_y) > 1.25 * min(pitch_x, pitch_y)))


def _strip_tabs(current):
    """Only small marks just above interior dividers of a complete second pass."""
    grid = current.panel_grid
    if not grid or grid.source != "reference" or grid.rows != 3 or grid.columns < 3:
        return ()
    extra = len(current.candidates) - grid.columns * grid.rows
    if not 0 < extra < grid.columns:
        return ()
    layout = _assignments(current)
    if layout.missing:
        return ()
    dx, dy = np.median(np.diff(grid.x_lines_px)), np.median(np.diff(grid.y_lines_px))
    tabs = set()
    keep = []
    for m, c in zip(layout.matches, current.candidates):
        if m.status == "matched":
            if m.residual_px > .20 * min(dx, dy):
                return ()
            keep.append(c)
            continue
        x, y, w, h = c.bounding_box_px
        if m.status != "outlier" or w > .5 * dx or h > .5 * dy:
            return ()
        col, row = layout.coordinates(*c.center_px)
        seam = round(col + .5)
        if (not 0 < seam < grid.columns or seam in tabs
                or abs(col + .5 - seam) > .10 or not -.85 < row < -.5
                or layout.coordinates(x + w/2, y + h/2)[1] >= -.5):
            return ()
        tabs.add(seam)
    return tuple(keep) if len(tabs) == extra else ()


def _fused_strip(current):
    """Keep well-located motifs when one duplicate encloses the whole strip."""
    grid = current.panel_grid
    if not grid or grid.source != "reference" or grid.rows != 3 or grid.columns < 3:
        return {}
    count = grid.rows * grid.columns
    if not count / 2 <= len(current.candidates) - 1 < count - 1:
        return {}
    layout = _assignments(current)
    if not layout.reliable or len(layout.missing) < 2:
        return {}
    width = grid.x_lines_px[-1] - grid.x_lines_px[0]
    height = grid.y_lines_px[-1] - grid.y_lines_px[0]
    pitch = min(width / grid.columns, height / grid.rows)
    known = {}
    for m, c in zip(layout.matches, current.candidates):
        x, y, w, h = c.bounding_box_px
        if m.status == "duplicate" and w >= width and h >= height:
            if all(x <= gap.center_px[0] <= x+w and y <= gap.center_px[1] <= y+h
                   for gap in layout.missing):
                continue
        if m.status != "matched" or m.residual_px > .20 * pitch or max(w, h) > pitch:
            return {}
        known[m.column, m.row] = c
    if len(known) != len(current.candidates)-1 or len({row for _, row in known}) != grid.rows:
        return {}
    return known


def _misassigned_strip(current):
    """Require off-grid noise plus duplicates or a perimeter fused to a whole column."""
    grid = current.panel_grid
    if not grid or grid.source != "reference" or grid.rows != 3:
        return False
    if len(current.candidates) < grid.columns * grid.rows:
        return False
    layout = _assignments(current)
    if sum(m.status == "outlier" for m in layout.matches) < 2:
        return False
    if not layout.missing:
        return any(m.status == "duplicate" for m in layout.matches)
    height = grid.y_lines_px[-1] - grid.y_lines_px[0]
    return any(m.column in (0, grid.columns-1) and c.bounding_box_px[3] > height
               and all(gap.column == m.column for gap in layout.missing)
               for m, c in zip(layout.matches, current.candidates))


def _fragmented(current, grid):
    """Require repeated assignments to the same printed cell, not just a new fit."""
    layout = layout_from_panel_grid([], grid)
    occupied = set()
    duplicates = 0
    for candidate in current.candidates:
        x, y = candidate.layout_center_px or candidate.center_px
        col, row = map(round, layout.coordinates(x, y))
        if 0 <= col < grid.columns and 0 <= row < grid.rows:
            duplicates += (col, row) in occupied
            occupied.add((col, row))
    return len(occupied) >= .5 * grid.columns * grid.rows and duplicates >= 2


def _split_columns(old, grid):
    """Each wide camera cell must coincide with two measured square cells."""
    if (grid.source != "verified_print" or grid.columns != 2 * old.columns
            or grid.rows not in (old.rows, old.rows + 1)):
        return False
    dx, dy = np.median(np.diff(grid.x_lines_px)), np.median(np.diff(grid.y_lines_px))
    if abs(dx / dy - 1) > .08:
        return False
    coarse = layout_from_panel_grid([], old)
    fine = layout_from_panel_grid([], grid)
    for row in range(old.rows):
        for col in range(old.columns):
            left = fine.cell_polygon(2*col, row)
            right = fine.cell_polygon(2*col+1, row)
            pair = (left[0], right[1], right[2], left[3])
            delta = np.subtract(coarse.cell_polygon(col, row), pair)
            if np.max(np.linalg.norm(delta, axis=1)) > .18 * min(dx, dy):
                return False
    return True


def _weak_fit(grid, previous):
    """Look for independent contradictions to an initial camera or seam estimate."""
    for plan in previous.get("detection_plans", ()):
        if plan.get("stage") != "grid":
            continue
        for fit in plan["hypotheses"]:
            if (fit["route"] != plan["selected_route"] or fit["evidence_source"] != "primary"
                    or (fit["columns"], fit["rows"]) != (grid.columns, grid.rows)):
                continue
            if (fit["evidence_count"] >= 3 * grid.columns * grid.rows
                    and fit["unique_assignment_fraction"] < .4 and fit["aligned_fraction"] < .4):
                return "merged"
            dx, dy = np.diff(grid.x_lines_px), np.diff(grid.y_lines_px)
            if (grid.source == "camera" and previous.get("layout_needs_review")
                    and 1.8 < np.median(dx) / np.median(dy) < 2.2
                    and fit["occupied_fraction"] < .4 and fit["aligned_fraction"] < .4
                    and fit.get("outside_fraction", 0) > .5):
                return "wide_columns"
            uneven = max(np.ptp(dx) / np.mean(dx), np.ptp(dy) / np.mean(dy)) > .30
            rectangular = abs(np.median(dx) / np.median(dy) - 1) > .06
            if fit["occupied_fraction"] < .9 and (
                    (uneven and fit["aligned_fraction"] < .6)
                    or (rectangular and fit["seam_support"] < .25)):
                return "distorted"
    return None


def _connected_parts(image, center, pitch, parts):
    """Require one interior foreground component to cover every fragment."""
    x, y = map(round, center)
    radius = int(.47 * pitch)
    h, w = image.shape[:2]
    if radius < 32 or min(x, y, w-x, h-y) < radius:
        return False
    tile = image[y-radius:y+radius, x-radius:x+radius]
    size = min(320, 2 * radius)
    tile = cv.resize(tile, (size, size), interpolation=cv.INTER_AREA)
    lab = cv.cvtColor(cv.GaussianBlur(tile, (5, 5), 0), cv.COLOR_BGR2LAB)
    # Estimate illumination from the perimeter so a shadow cannot join parts.
    yy, xx = np.indices((size, size))
    ring = np.minimum.reduce((xx, yy, size-1-xx, size-1-yy)) < size // 10
    plane = np.stack((xx / size, yy / size, np.ones_like(xx)), axis=-1)
    fit = np.linalg.lstsq(plane[ring], lab[ring], rcond=None)[0]
    distance = np.linalg.norm(lab - plane @ fit, axis=-1)
    threshold = max(9., np.percentile(distance[ring], 95) + 1.)
    count, labels, stats, _ = cv.connectedComponentsWithStats(np.uint8(distance > threshold))
    if count < 2:
        return False
    main = 1 + np.argmax(stats[1:, cv.CC_STAT_AREA])
    a, b, width, height, area = stats[main]
    if min(a, b, size-a-width, size-b-height) < .04 * size or area < .06 * size**2:
        return False
    scale = size / (2 * radius)
    for part in parts:
        a, b, width, height = part.bounding_box_px
        left, top = a-x+radius, b-y+radius
        if min(left, top, 2*radius-left-width, 2*radius-top-height) < 0:
            return False
        patch = labels[round(top*scale):round((top+height)*scale),
                       round(left*scale):round((left+width)*scale)]
        if not patch.size or np.mean(patch == main) < .30:
            return False
    return True


def _join_fragments(image, current):
    """Merge a few split illustrations without refitting any grid positions."""
    grid = current.panel_grid
    if (not grid or grid.source not in {"reference", "verified_print"}
            or grid.confidence < .8 or min(grid.rows, grid.columns) < 3
            or len(current.candidates) <= grid.rows * grid.columns):
        return None
    layout = _assignments(current)
    pitch = min(np.linalg.norm(layout.column_vector_px), np.linalg.norm(layout.row_vector_px))
    for gap in layout.missing:
        # A clipped outer column can contain only the fabric hem.
        if (grid.source != "reference" or gap.column not in (0, grid.columns-1)
                or min(gap.center_px[0], image.shape[1]-gap.center_px[0]) > .1 * pitch
                or not any(m.column == gap.column and c.source_incomplete
                           for m, c in zip(layout.matches, current.candidates))):
            return None
    cells = {(m.column, m.row) for m in layout.matches if m.status == "duplicate"}
    if not cells or len(cells) > grid.rows * grid.columns / 6:
        return None
    changes = {}
    for cell in cells:
        matches = [m for m in layout.matches if (m.column, m.row) == cell]
        parts = [current.candidates[m.detection_id] for m in matches]
        if (len(parts) > 3 or any(c.source_incomplete for c in parts)
                or not _connected_parts(image, layout.position(*cell), pitch, parts)):
            return None
        boxes = [c.bounding_box_px for c in parts]
        x, y = min(b[0] for b in boxes), min(b[1] for b in boxes)
        width = max(b[0]+b[2] for b in boxes) - x
        height = max(b[1]+b[3] for b in boxes) - y
        if max(width, height) > .8 * pitch:
            return None
        for m in matches:
            changes[m.detection_id] = None
        match = next(m for m in matches if m.status == "matched")
        owner = match.detection_id
        changes[owner] = replace(
            current.candidates[owner], bounding_box_px=(x, y, width, height),
            area_px=sum(c.area_px for c in parts),
            layout_center_px=current.candidates[owner].layout_center_px or match.observed_px,
            extent_checked=all(c.extent_checked for c in parts),
            artwork_extent_uncertain=any(c.artwork_extent_uncertain for c in parts),
            artwork_support_boxes_px=tuple(box for c in parts for box in
                                           (c.artwork_support_boxes_px or (c.bounding_box_px,))),
            review_reasons=tuple(dict.fromkeys(reason for c in parts for reason in c.review_reasons)))
    result = replace(current, candidates=tuple(changes.get(i, c) for i, c in enumerate(current.candidates)
                                               if changes.get(i, c) is not None))
    if any(m.status == "duplicate" for m in _assignments(result).matches):
        return None
    return result


def recover_layout(image, reference, settings, progress, current, previous, *, registered=None):
    """Keep the original unless independent evidence explains a specific failure."""
    repair = previous.get("reference_applied") and _misassigned_strip(current)
    joined = None if repair else _join_fragments(image, current)
    if joined is not None:
        result = joined
        route = "connected_parts"
        diagnostics = dict(previous)
        diagnostics["grid_notes"] = [*previous.get("grid_notes", ()),
                                     "Grouped connected artwork within existing cells. Check these sections."]
    elif current.panel_grid and current.panel_grid.source == "verified_print":
        return None
    elif previous.get("reference_applied"):
        retained = _strip_tabs(current)
        known = _fused_strip(current)
        if reference is None or not (repair or retained or known or _merged(current, image.shape)):
            return None
        progress("Checking artwork against the fabric")
        detector = _RegisteredContrast()
        detector.registered = registered
        # A tab check keeps the original fully reviewed candidates. The
        # secondary candidates only corroborate coverage and ownership.
        detector.confirm_only = bool(retained)
        detector.parallel_outlines = not detector.confirm_only
        detector.bed_reference = reference
        detector.progress_callback = progress
        try:
            result = detector._detect_primary(image, settings)
        except _NoRegistration:
            return None
        if not detector.accepted or not _supported(result, image.shape, detector.mask):
            return None
        grid, old = result.panel_grid, current.panel_grid
        if repair or retained or known:
            # Only reassign artwork. Keep every previously measured cut centre.
            if (grid.columns, grid.rows) != (old.columns, old.rows):
                return None
            result = replace(result, panel_grid=old)
            if not _supported(result, image.shape, detector.mask):
                return None
            pitch = min(np.median(np.diff(old.x_lines_px)), np.median(np.diff(old.y_lines_px)))
            if any(m.residual_px > .30 * pitch for m in _assignments(result).matches):
                return None
            if retained:
                result = replace(current, candidates=retained)
            if known:
                # Only fill gaps with observed artwork, never extrapolate a cut.
                if grid.source != old.source:
                    return None
                before = _assignments(current)
                measured = layout_from_panel_grid([], grid)
                centers = []
                for row in range(grid.rows):
                    for col in range(grid.columns):
                        point = measured.position(col, row)
                        if (col, row) in known:
                            fixed = before.position(col, row)
                            if np.linalg.norm(np.subtract(point, fixed)) > .05 * pitch:
                                return None
                            point = fixed
                        centers.append(point)
                grid = replace(grid, cell_centers_px=tuple(centers))
                candidates = tuple(known.get((m.column, m.row), c)
                                   for m, c in zip(_assignments(result).matches, result.candidates))
                result = replace(current, candidates=candidates, panel_grid=grid)
            if retained or known:
                if not _supported(result, image.shape, detector.mask):
                    return None
        elif (len(result.candidates) < 1.5 * len(current.candidates)
              or min(grid.columns, grid.rows) < 3
              or (old and (grid.columns <= old.columns or grid.rows <= old.rows))):
            return None
        if retained:
            route = "strip_tabs"
            diagnostics = dict(previous)
            diagnostics["grid_notes"] = [*previous.get("grid_notes", ()),
                                         "Excluded marks above the printed dividers. Check the top edge."]
        else:
            route = "registered_contrast"
            diagnostics = detector.last_diagnostics
            diagnostics["grid_notes"].append("Recovered separate motifs on the registered fabric.")
    else:
        old = current.panel_grid
        if old and old.source in {"camera", "automatic"}:
            reason = _weak_fit(old, previous)
            if not reason:
                return None
        else:
            reason = "fragmented"
            if not previous.get("layout_needs_review") or len(current.candidates) < 9:
                return None
            if old and (old.source != "fabric" or len(current.candidates) <= old.columns * old.rows
                        or not any(m.status == "duplicate" for m in _assignments(current).matches)):
                return None
        progress("Measuring the orientation of printed divisions")
        result = detect_colour_divisions(image, settings, progress)
        if result is None or not _supported(result, image.shape, None):
            return None
        grid = result.panel_grid
        if reason == "fragmented" and not _fragmented(current, grid):
            return None
        if reason == "wide_columns":
            if not _split_columns(old, grid):
                return None
        elif reason == "merged":
            if (grid.columns, grid.rows) != (2 * old.columns, 2 * old.rows):
                return None
        elif old and (old.columns, old.rows) != (grid.columns, grid.rows):
            return None
        route = "colour_divisions"
        diagnostics = dict(detector_revision=DETECTOR_REVISION,
                           reference_status=previous.get("reference_status", "No empty-bed reference"),
                           reference_applied=False, timings_seconds={},
                           grid_notes=list(result.panel_grid.review_reasons))
    diagnostics.update(identity=run_identity(image, reference, asdict(settings), route=route),
                       image_size_px=list(image.shape[1::-1]), settings=asdict(settings),
                       result_sha256=result_identity(result.candidates, result.panel_grid),
                       grid=asdict(result.panel_grid), layout_needs_review=True,
                       candidates_after_cleanup=len(result.candidates),
                       recovery={"route": route, "previous_count": len(current.candidates)})
    return result, diagnostics
