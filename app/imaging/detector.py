"""Classical OpenCV motif detection for the prototype."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from time import perf_counter

import cv2
import numpy as np

from .panel_grid import PanelGrid
from .visual_grid import infer_printed_panel_grid
from .pattern_grid import infer_repeated_artwork
from .camera_panel import infer_camera_panel, source_grid, project_points
from .grid_validation import contradicts_artwork
from .grid_guidance import extend_visual_grid, preserve_spanning_artwork
from .analysis_frame import fabric_analysis_bounds, translate_grid
from .extent_review import review_extents
from .scene_profile import POLICY, profile_scene, illumination_view
from .detection_plan import choose_grid, grid_evidence, grid_distance, plan_zones, stable_artwork_grid
from .run_diagnostics import run_identity, result_identity
from .region_analysis import segment_zone
from .contrast_grid import infer_contrast_geometry
from .seam_grid import infer_seam_grid
from .composition_evidence import shared_compositions
from .content_preservation import foreground_mask, preservation


DETECTOR_REVISION = "2026-11-30-printed-grid-review"


@dataclass(frozen=True, slots=True)
class DetectorSettings:
    sensitivity: int = 65
    minimum_area_px: int = 500
    morphological_cleanup: float = 0.25
    merge_distance_px_x: float = 14.0
    merge_distance_px_y: float = 14.0
    layout_mode: str = "auto"
    adaptive_planning: bool = True


@dataclass(frozen=True, slots=True)
class MotifCandidate:
    center_px: tuple[float, float]
    bounding_box_px: tuple[int, int, int, int]
    score: float
    area_px: int
    layout_center_px: tuple[float, float] | None = None
    review_reasons: tuple[str, ...] = ()
    source_incomplete: bool = False
    extent_checked: bool = False
    artwork_extent_uncertain: bool = False
    artwork_support_boxes_px: tuple[tuple[int,int,int,int], ...] = ()


@dataclass(frozen=True, slots=True)
class DetectionResult:
    candidates: tuple[MotifCandidate, ...]
    panel_grid: PanelGrid | None = None
    blank_margin_rows: tuple[int, ...] = ()


def _scale_candidate(candidate,sx,sy,width,height):
    x,y,w,h = candidate.bounding_box_px
    left,top = max(0,int(np.floor(x*sx))),max(0,int(np.floor(y*sy)))
    right,bottom = min(width,int(np.ceil((x+w)*sx))),min(height,int(np.ceil((y+h)*sy)))
    return replace(candidate,center_px=(candidate.center_px[0]*sx,candidate.center_px[1]*sy),
        bounding_box_px=(left,top,max(1,right-left),max(1,bottom-top)),
        area_px=max(1,round(candidate.area_px*sx*sy)),
        artwork_support_boxes_px=tuple((int(np.floor(bx*sx)),int(np.floor(by*sy)),
            max(1,int(np.ceil((bx+bw)*sx))-int(np.floor(bx*sx))),
            max(1,int(np.ceil((by+bh)*sy))-int(np.floor(by*sy))))
            for bx,by,bw,bh in candidate.artwork_support_boxes_px),
        layout_center_px=((candidate.layout_center_px[0]*sx,candidate.layout_center_px[1]*sy)
                          if candidate.layout_center_px is not None else None))


def _inside_fabric(candidate: MotifCandidate, mask: np.ndarray | None) -> bool:
    if mask is None:
        return True
    x, y = candidate.center_px
    h, w = mask.shape
    return 0 <= x < w and 0 <= y < h and bool(mask[int(y), int(x)])


def _project_support_boxes(contours,transform,offset=(0,0)):
    boxes=[]
    for contour in contours:
        points=np.asarray(contour,float)+offset
        # Project the supported pixel cells, not empty corners of their union.
        cells=np.concatenate([points+delta for delta in ((0,0),(1,0),(1,1),(0,1))])
        source=project_points(cells,transform)
        x,y=np.floor(source.min(axis=0)).astype(int)
        right,bottom=np.ceil(source.max(axis=0)).astype(int)
        boxes.append((int(x),int(y),int(right-x),int(bottom-y)))
    return tuple(boxes)


def _consolidate_grid_candidates(
    candidates: tuple[MotifCandidate, ...], panel_grid: PanelGrid,
) -> tuple[MotifCandidate, ...]:
    """Combine nearby fragments without hiding distinct artwork in one cell.

    All reliable grid sources share the same ownership rules. A grid boundary
    is not evidence that unexplained marks outside it are disposable.
    """
    if panel_grid.confidence < .78 and panel_grid.source != "manual":
        return candidates
    from .logical_layout import LayoutObservation, layout_from_panel_grid

    observations = [
        LayoutObservation(
            index,
            (x + width / 2., y + height / 2.),
            candidate.bounding_box_px,
            candidate.layout_center_px,
        )
        for index, candidate in enumerate(candidates)
        for x, y, width, height in [candidate.bounding_box_px]
    ]
    layout = layout_from_panel_grid(observations, panel_grid)
    matches = {match.detection_id: match for match in layout.matches}
    grouped: dict[tuple[int, int], list[int]] = {}
    unresolved = []
    for index in range(len(candidates)):
        match = matches[index]
        if match.column is None or match.row is None or match.status == "outlier":
            # A fabric outline establishes where the cloth ends, but not where
            # all printed cells end. Preserve unexplained in-fabric artwork.
            unresolved.append(replace(candidates[index], review_reasons=tuple(dict.fromkeys(
                (*candidates[index].review_reasons, "Artwork outside the proposed printed grid")))))
            continue
        grouped.setdefault((match.column, match.row), []).append(index)

    spacing = min(
        np.linalg.norm(layout.column_vector_px),
        np.linalg.norm(layout.row_vector_px),
    )
    consolidated = []
    for cell, indexes in grouped.items():
        primary_index = max(indexes, key=lambda index: candidates[index].area_px)
        primary = candidates[primary_index]
        merged = [primary]
        for index in indexes:
            if index == primary_index:
                continue
            candidate = candidates[index]
            distance = np.linalg.norm(
                np.asarray(candidate.center_px) - primary.center_px
            )
            ax, ay, aw, ah = primary.bounding_box_px
            bx, by, bw, bh = candidate.bounding_box_px
            overlaps = (
                min(ax + aw, bx + bw) >= max(ax, bx)
                and min(ay + ah, by + bh) >= max(ay, by)
            )
            gap = np.hypot(max(ax-bx-bw, bx-ax-aw, 0), max(ay-by-bh, by-ay-ah, 0))
            accessory = (candidate.area_px <= primary.area_px*.25 and gap <= spacing*.20)
            if overlaps or distance <= spacing * .24 or accessory:
                merged.append(candidate)
            else:
                unresolved.append(candidate)
        left = min(item.bounding_box_px[0] for item in merged)
        top = min(item.bounding_box_px[1] for item in merged)
        right = max(item.bounding_box_px[0] + item.bounding_box_px[2] for item in merged)
        bottom = max(item.bounding_box_px[1] + item.bounding_box_px[3] for item in merged)
        # A distant mark in the same cell must not enlarge the artwork extent.
        if right - left > spacing * 1.15 or bottom - top > spacing * 1.15:
            unresolved.extend(merged[1:])
            merged = [primary]
            left, top, width, height = primary.bounding_box_px
            right, bottom = left + width, top + height
        if len(merged) == 1:
            consolidated.append(primary)
            continue
        consolidated.append(MotifCandidate(
            ((left + right) / 2., (top + bottom) / 2.),
            (left, top, right - left, bottom - top),
            max(item.score for item in merged),
            sum(item.area_px for item in merged),
            primary.layout_center_px,
            tuple(dict.fromkeys(reason for item in merged for reason in item.review_reasons)),
            any(item.source_incomplete for item in merged),
            extent_checked=all(item.extent_checked for item in merged),
            artwork_extent_uncertain=any(item.artwork_extent_uncertain for item in merged),
            artwork_support_boxes_px=tuple(box for item in merged for box in (
                item.artwork_support_boxes_px if item.artwork_extent_uncertain else (item.bounding_box_px,))),
        ))
    return tuple(sorted(consolidated + unresolved, key=lambda item: (
        item.center_px[1], item.center_px[0],
    )))


@dataclass(frozen=True, slots=True)
class _RawComponent:
    bounding_box_px: tuple[int, int, int, int]
    area_px: int
    contrast: float
    label_id: int = 0


class MotifDetector:
    """Locate visually distinct connected regions without classifying them."""

    confirm_only = False
    parallel_outlines = False

    def __init__(self):
        self.bed_reference = None
        self.reference_status = "No empty-bed reference"
        self.last_diagnostics = {}
        self._grid_notes = []
        self._plans = []
        self._ambiguous_grids = []
        self.progress_callback = None

    def _progress(self, stage):
        if self.progress_callback is not None:
            self.progress_callback(stage)

    def detect_with_layout(self, image_bgr, settings):
        started = perf_counter()
        # Evidence belongs to one click, never to the next photo or reference.
        self._registered_pass = {"allow_deferral": settings.layout_mode == "auto"
                                 and settings.adaptive_planning}
        try:
            result = self._detect_primary(image_bgr, settings)
        finally:
            registered, self._registered_pass = self._registered_pass, None
        if not registered["allow_deferral"]:
            return result
        recovery = self._try_recovery(image_bgr, settings, result, registered)
        if recovery is not None:
            result, self.last_diagnostics = recovery
        elif registered.get("deferred"):
            # Never publish a provisional fit. Reuse only the raw registered
            # layout, with deferral disabled so all outlines are checked.
            self._progress("Reviewing the original panel sections")
            self._registered_pass = {"retry": registered}
            try:
                result = self._detect_primary(image_bgr, settings)
            finally:
                self._registered_pass = None
        else:
            return result
        self.last_diagnostics["timings_seconds"]["total"] = perf_counter() - started
        return result

    def _try_recovery(self, image_bgr, settings, result, registered):
        if not result.candidates or (result.panel_grid is not None and
                result.panel_grid.source not in {"reference", "fabric", "camera", "automatic",
                                                 "verified_print"}):
            return None
        from .alternative import recover_layout
        try:
            return recover_layout(image_bgr, self.bed_reference, settings, self._progress,
                                  result, self.last_diagnostics, registered=registered)
        except (cv2.error, ValueError, np.linalg.LinAlgError):
            # A failed secondary fit must not lose the usable primary result.
            # Let the worker's cancellation exception propagate normally.
            from app.diagnostics_log import get_logger
            get_logger().exception("Panel recovery failed, retaining primary detection")
            return None

    def _detect_primary(self, image_bgr, settings):
        try:
            result = self._detect_bounded_layout(image_bgr,settings)
            if settings.layout_mode != "auto" or result.panel_grid is None or not result.candidates:
                return result
            from .grid_review import review_grid
            started = perf_counter()
            detected = result.panel_grid
            grid = review_grid(image_bgr,detected)
            diagnostics = self.last_diagnostics
            if grid is not detected:
                result = replace(result,panel_grid=grid)
                diagnostics.update(grid=asdict(grid),result_sha256=result_identity(result.candidates,grid),
                                   layout_needs_review=diagnostics['layout_needs_review'] or bool(grid.review_reasons))
                diagnostics['grid_notes'].extend(('Aligned cuts to shared printed divisions', *grid.review_reasons))
            elif any('Competing panel layouts' in note for note in grid.review_reasons):
                diagnostics['layout_needs_review'] = True
            timings = diagnostics['timings_seconds']
            timings['print_alignment'] = perf_counter()-started
            timings['total'] += timings['print_alignment']
            return result
        finally:
            self._contrast_cache = None

    def _detect_bounded_layout(self, image_bgr, settings):
        """Bound global work; return all public geometry in original pixels."""
        from .analysis_frame import scale_grid
        self._validate_image(image_bgr)
        started = perf_counter()
        h,w = image_bgr.shape[:2]
        # Retain medium-resolution originals: resampling them can change faint
        # components and phase without meaningful memory savings. Larger inputs
        # use the smaller working tier, so expensive work remains bounded.
        factor = (1. if max(h,w) <= POLICY.max_native_detection_side
                  else POLICY.max_detection_side/max(h,w))
        if factor == 1.:
            result = self._detect_at_analysis_resolution(image_bgr,settings)
            self.last_diagnostics['analysis_frame'] = {
                'source_size_px':[w,h],'working_size_px':[w,h],'scale_xy':[1.,1.],
                'max_side_px':POLICY.max_native_detection_side,
                'large_image_working_side_px':POLICY.max_detection_side,'public_geometry':'source_pixels'}
            return result
        small = cv2.resize(image_bgr,(max(1,round(w*factor)),max(1,round(h*factor))),
                           interpolation=cv2.INTER_AREA)
        sx,sy = small.shape[1]/w,small.shape[0]/h
        local_settings = replace(settings,minimum_area_px=max(1,round(settings.minimum_area_px*sx*sy)),
            merge_distance_px_x=settings.merge_distance_px_x*sx,
            merge_distance_px_y=settings.merge_distance_px_y*sy)
        result = self._detect_at_analysis_resolution(small,local_settings)
        grid = scale_grid(result.panel_grid,1/sx,1/sy)
        self._progress('Verifying section boundaries and artwork in original-image regions')
        fine_started = perf_counter()
        if grid is not None and grid.source in {'local_contrast','observations'}:
            from .section_evidence import refine_artwork_sections
            grid = refine_artwork_sections(image_bgr,grid)
        candidates = tuple(_scale_candidate(c,1/sx,1/sy,w,h) for c in result.candidates)
        candidates = review_extents(image_bgr,candidates,grid)
        diagnostics = self.last_diagnostics
        diagnostics.update(identity=run_identity(image_bgr,self.bed_reference,asdict(settings)),
            settings=asdict(settings),image_size_px=[w,h],grid=asdict(grid) if grid else None,
            result_sha256=result_identity(candidates,grid),
            compositions_needing_extent_review=sum(bool(c.review_reasons) for c in candidates),
            analysis_frame={'source_size_px':[w,h],'working_size_px':[small.shape[1],small.shape[0]],
                'scale_xy':[sx,sy],'max_side_px':POLICY.max_native_detection_side,
                'large_image_working_side_px':POLICY.max_detection_side,
                'public_geometry':'source_pixels','detection_plans_geometry':'working_pixels'})
        if diagnostics.get('analysis_bounds_px') is not None:
            left,top,right,bottom = diagnostics['analysis_bounds_px']
            diagnostics['analysis_bounds_px'] = [left/sx,top/sy,right/sx,bottom/sy]
        if diagnostics.get('illumination') is not None:
            first,last = diagnostics['illumination']['affected_y_px']
            diagnostics['illumination']['affected_y_px'] = [round(first/sy),round(last/sy)]
        diagnostics['timings_seconds']['source_detail_review'] = perf_counter()-fine_started
        diagnostics['timings_seconds']['total'] = perf_counter()-started
        return DetectionResult(candidates,grid)

    def _reference_evidence(self, image, identity):
        from .bed_reference import locate_fabric
        registered = getattr(self, "_registered_pass", None)
        if registered and "retry" in registered:
            retry = registered["retry"]
            if retry.get("key") == identity["input_sha256"] and "raw" in retry:
                return retry["evidence"]
            registered.clear()
        evidence = locate_fabric(image, self.bed_reference)
        if registered is not None and evidence.mask is not None:
            registered.update(key=identity["input_sha256"], evidence=evidence)
        return evidence

    def _registered_layout(self, image, settings, mask):
        registered = getattr(self, "_registered_pass", None)
        if registered and "retry" in registered:
            retry = registered["retry"]
            self._plans.extend(retry["plans"])
            self._grid_notes.extend(retry["notes"])
            self._ambiguous_grids.extend(retry["ambiguous"])
            return retry["raw"]
        analysis = image.copy()
        analysis[mask == 0] = np.median(image[mask > 0], axis=0)
        result = self._detect_layout(analysis, settings)
        if registered is not None:
            # Keep the raw fit, before any trimming or review. The planner also
            # records competing grids used later in the consistency checks.
            registered.update(raw=result, plans=tuple(self._plans),
                              notes=tuple(self._grid_notes), ambiguous=tuple(self._ambiguous_grids))
        return result

    def _detect_at_analysis_resolution(self, image_bgr, settings):
        from .bed_reference import locate_bright_fabric, extend_to_fabric
        from .logical_layout import LayoutObservation, fit_logical_layout, layout_from_panel_grid
        self._validate_image(image_bgr)
        self._contrast_cache = {}
        started = perf_counter()
        timings = {}
        self._progress('Analysing image and bed reference')
        identity = run_identity(image_bgr, self.bed_reference, asdict(settings))
        self._grid_notes = []
        self._plans = []
        self._ambiguous_grids = []
        scene = profile_scene(image_bgr) if settings.adaptive_planning else None
        evidence = (self._reference_evidence(image_bgr, identity)
                    if self.bed_reference is not None else None)
        self.reference_status = evidence.reason if evidence else "No empty-bed reference"
        matched_reference = evidence is not None and evidence.mask is not None
        if not matched_reference:
            evidence = locate_bright_fabric(image_bgr) if settings.layout_mode == "auto" else None
        mask = evidence.mask if evidence is not None else None
        detection_image = image_bgr
        illumination = None
        if settings.adaptive_planning and settings.layout_mode == 'auto' and not matched_reference:
            alternate = illumination_view(image_bgr, mask)
            if alternate is not None:
                detection_image, illumination = alternate
                expanded = locate_bright_fabric(detection_image)
                if expanded.mask is not None:
                    # A shadow can make the original support incomplete. Keep
                    # either view's evidence, never intersect away dark artwork.
                    mask = cv2.bitwise_or(mask, expanded.mask)
        # Where there is fabric is independent of the permission to recover
        # artwork outside a tentative mask. Keep this evidence so peripheral
        # strip removal still runs after an appearance recovery clears `mask`.
        fabric_mask = mask
        analysis_bounds = None
        timings['reference_and_illumination'] = perf_counter()-started
        phase = perf_counter()
        self._progress('Comparing panel layouts')
        printed = (self._detect_printed_partition(image_bgr,settings)
                   if settings.adaptive_planning and settings.layout_mode == 'auto'
                   and not matched_reference else None)
        if printed is not None:
            result = printed
            # The independently verified cloth perimeter includes shadowed
            # cells that a tentative bright foreground mask may have missed.
            mask = fabric_mask = None
        elif mask is not None and not np.any(mask):
            result = DetectionResult(())
        elif matched_reference:
            result = self._registered_layout(image_bgr, settings, mask)
        else:
            # Preserve the original camera/seam evidence. Only the segmentation
            # candidates are masked; source pixels and calibration never change.
            if mask is not None and settings.layout_mode == "auto":
                left, top, right, bottom = fabric_analysis_bounds(mask)
                analysis_bounds = [left, top, right, bottom]
                local = self._detect_layout(detection_image[top:bottom, left:right], settings,
                                            fabric_mask=mask[top:bottom, left:right],
                                            geometry_image=(image_bgr[top:bottom, left:right]
                                                            if illumination is not None else None))
                self._ambiguous_grids = [translate_grid(g, left, top) for g in self._ambiguous_grids]
                candidates = tuple(replace(c,
                    center_px=(c.center_px[0]+left, c.center_px[1]+top),
                    bounding_box_px=(c.bounding_box_px[0]+left, c.bounding_box_px[1]+top,
                                     *c.bounding_box_px[2:]),
                    artwork_support_boxes_px=tuple((bx+left,by+top,bw,bh)
                        for bx,by,bw,bh in c.artwork_support_boxes_px),
                    layout_center_px=((c.layout_center_px[0]+left, c.layout_center_px[1]+top)
                                      if c.layout_center_px is not None else None),
                ) for c in local.candidates)
                result = DetectionResult(candidates, translate_grid(local.panel_grid, left, top))
            else:
                result = self._detect_layout(detection_image, settings, fabric_mask=mask,
                                             geometry_image=image_bgr if illumination is not None else None)
        provisional_grid = result.panel_grid
        inferred_grid = (provisional_grid is not None and provisional_grid.confidence >= .78)
        if (printed is None and settings.adaptive_planning and settings.layout_mode == 'auto'
                and not matched_reference and (not inferred_grid or provisional_grid.source == 'automatic')):
            from .printed_partition import infer_straight_printed_partition
            panel = infer_straight_printed_partition(image_bgr)
            # A geometric grid may have a high score after dim cell boundaries
            # merged adjacencies. Replace it only with corroborated subdivisions,
            # not with a different count based on the same motif fragments.
            subdivides = (panel is not None and inferred_grid
                          and panel.grid.columns >= provisional_grid.columns
                          and panel.grid.rows >= provisional_grid.rows
                          and panel.grid.columns * panel.grid.rows >
                              provisional_grid.columns * provisional_grid.rows)
            if panel is not None and (not inferred_grid or subdivides):
                printed = self._detect_printed_partition(image_bgr, settings, panel=panel)
                if printed is not None:
                    result = printed
                    mask = fabric_mask = None
                    analysis_bounds = None
        timings['layout'] = perf_counter()-phase
        phase = perf_counter()
        self._progress('Checking composition ownership')
        if (settings.adaptive_planning and settings.layout_mode == 'auto'
                and not matched_reference and printed is None):
            result, recovered = self._coordinate_appearance(image_bgr, settings, result, mask)
            result,whole_recovered=self._compare_whole_layout(image_bgr,settings,result)
            recovered=recovered or whole_recovered
            from .compound_grid import infer_compound_grid
            compound=infer_compound_grid(image_bgr,result)
            if compound is not None:
                grid,groups,support=compound
                issues=(('Illumination compensation used; check small and faint artwork',)
                    if support.get('illumination_compensated') else ())
                whole=tuple(MotifCandidate((x+w/2,y+h/2),(x,y,w,h),grid.confidence,area,anchor,issues)
                    for (x,y,w,h),area,anchor in groups)
                content=foreground_mask(image_bgr)
                if content is None and support.get('illumination_compensated'):
                    # Two supported lighting views agreed. Require containment
                    # of the entire original boxes, a stronger geometric veto.
                    content=np.ones(image_bgr.shape[:2],bool)
                kept=preservation(result.candidates,whole,content)
                accepted=kept is not None and kept['approved']
                self._plans.append({'stage':'compound_grid_comparison','accepted':accepted,
                    'content_preservation':kept,**support})
                if accepted:
                    result=DetectionResult(whole,grid);recovered=True
                    self._grid_notes.append('Repeated primary/cluster roles and wider between-group corridors agree')
            if not recovered and result.panel_grid is None:
                from .hierarchical_compositions import infer_hierarchical_compositions
                hierarchy=infer_hierarchical_compositions(image_bgr)
                if hierarchy is not None:
                    grid,groups,support=hierarchy
                    issues=(('Illumination compensation used; check small and faint artwork',)
                            if support.get('illumination_compensated') else ())
                    whole=tuple(MotifCandidate((x+w/2,y+h/2),(x,y,w,h),grid.confidence,area,anchor,issues)
                                for (x,y,w,h),area,anchor in groups)
                    # Small-scale repetition has already been checked against
                    # all ink and multiple independent primary-anchor readings.
                    result=DetectionResult(whole,grid)
                    recovered=True
                    self._plans.append({'stage':'hierarchical_compositions',**support})
                    self._grid_notes.append('Repeated primary anchors and complete small-part ownership agree')
            if recovered:
                # Original-pixel local support supersedes a tentative bright mask
                # for keeping shadowed artwork; `fabric_mask` still records where
                # cloth was seen, for peripheral strip removal below.
                mask = None
                analysis_bounds = None
        timings['appearance'] = perf_counter()-phase
        phase = perf_counter()
        self._progress('Checking complete artwork and image boundaries')
        review_layout = False
        if printed is None and settings.adaptive_planning and settings.layout_mode == 'auto' and not matched_reference:
            grid = result.panel_grid
            sparse = any(h['eligible'] and h['route'] == plan.get('selected_route')
                         and h['occupied_fraction'] < .5 and h['aligned_fraction'] < .5
                         for plan in self._plans if plan['stage'] == 'grid'
                         for h in plan['hypotheses'])
            chroma = any(p.get('accepted') and p.get('channel') == 'chroma' for p in self._plans)
            if grid is None or sparse or (chroma and grid.source == 'local_contrast'):
                rescue = self._check_frame_ownership(image_bgr, settings, result, sparse)
                if rescue is not None:
                    result = rescue
                    mask = fabric_mask = None
                else:
                    review_layout = sparse or grid is None
        candidates = tuple(c for c in result.candidates if _inside_fabric(c, mask))
        observations = [LayoutObservation(i, (x+bw/2, y+bh/2), c.bounding_box_px,
                                          c.layout_center_px)
                        for i, c in enumerate(candidates)
                        for x, y, bw, bh in [c.bounding_box_px]]
        grid = result.panel_grid
        layout = (layout_from_panel_grid(observations, grid) if grid and grid.confidence >= .78
                  else fit_logical_layout(observations))
        extended = (extend_to_fabric(layout, mask)
                    if matched_reference and settings.layout_mode == "auto" else None)
        if mask is not None and grid is None and layout.reliable and settings.layout_mode == "auto":
            # An unregistered bright boundary is sufficient to remove bed
            # marks, but not to fill blank fabric margins with extra rows.
            # Keep exactly the artwork-supported extent for consolidation.
            origin, col, row = layout.origin_px, layout.column_vector_px, layout.row_vector_px
            if extended is None:
                extended = PanelGrid(
                    tuple(origin[0] + (c-.5)*col[0] + row[0]*(layout.rows-1)/2
                          for c in range(layout.columns+1)),
                    tuple(origin[1] + (r-.5)*row[1] + col[1]*(layout.columns-1)/2
                          for r in range(layout.rows+1)),
                    layout.confidence, "fabric", (origin, col, row), layout.projection,
                )
        final_grid = extended or grid
        from .visual_grid import refine_printed_boundaries
        refined = refine_printed_boundaries(image_bgr,final_grid)
        if refined != final_grid:
            self._grid_notes.append('Refined printed boundaries with sustained local seams; retained individual cell sizes')
            final_grid = refined
        from .grid_guidance import restrict_grid_to_fabric, clip_lattice_off_image
        if result.blank_margin_rows:
            # Refine on the original grid first so dropping its hem cannot move
            # the corners and centres of neighbouring printed cells.
            from .grid_guidance import _trim_unsupported_strips
            supported = np.ones((final_grid.rows, final_grid.columns), dtype=bool)
            supported[list(result.blank_margin_rows), :] = False
            final_grid = _trim_unsupported_strips(final_grid, supported)
            self._grid_notes.append('Removed bare cloth beyond the closing printed rule')
        restricted = restrict_grid_to_fabric(final_grid,candidates,fabric_mask)
        if restricted != final_grid:
            self._grid_notes.append('Removed peripheral grid strips with no fabric or artwork support')
            final_grid = restricted
        # A regular lattice can extrapolate a row or column past the photographed
        # edge (the grey seventh column, centred off-frame). Drop any band whose
        # cells all lie outside the image; a cut there would run onto the bed.
        if final_grid is not None and final_grid.lattice is not None:
            clipped = clip_lattice_off_image(final_grid,image_bgr.shape)
            if clipped != final_grid:
                self._grid_notes.append('Dropped a lattice band extrapolated off the photographed edge')
                final_grid = clipped
        for ambiguous in self._ambiguous_grids:
            if final_grid is not None and grid_distance(final_grid, ambiguous) < .08:
                final_grid = replace(final_grid, review_reasons=tuple(dict.fromkeys((
                    *final_grid.review_reasons,
                    'Competing panel layouts have similar support; verify grid position'))))
        from .section_evidence import supported_missing_compositions, supported_outer_columns
        recovered = supported_missing_compositions(image_bgr,candidates,final_grid,
                                                  layout=layout if final_grid is None else None)
        if (final_grid is not None and final_grid.source == 'local_contrast'
                and any(p.get('accepted') and p.get('channel') == 'shared_background' for p in self._plans)):
            previous_left = final_grid.x_lines_px[0]
            final_grid, exterior, uncertain_edge = supported_outer_columns(image_bgr, candidates, final_grid)
            if exterior:
                first = final_grid.x_lines_px.index(previous_left)
                for item in recovered:
                    c,r = item['cell']
                    item['cell'] = (c+first,r)
                self._grid_notes.append('Additional columns verified from artwork in each outer cell')
            recovered.extend(exterior)
            review_layout |= uncertain_edge
        if recovered:
            additions=[]
            for item in recovered:
                x,y,w,h=item['box']
                support=_project_support_boxes(item['support_contours'],item['inverse'])
                additions.append(MotifCandidate((x+w/2,y+h/2),item['box'],item['score'],item['area'],
                    item['anchor'],item['issues'],extent_checked=True,
                    artwork_extent_uncertain=item['uncertain'],artwork_support_boxes_px=tuple(support)))
            candidates=tuple(sorted((*candidates,*additions),key=lambda c:(c.center_px[1],c.center_px[0])))
            self._plans.append({'stage':'supported_gap_recovery','cells':[item['cell'] for item in recovered],
                                'requires_coherent_two_reading_ink':True})
        registered = getattr(self, "_registered_pass", None)
        if (registered and registered.get("allow_deferral") and matched_reference
                and final_grid and final_grid.source == "reference" and final_grid.rows == 2
                and candidates):
            # A merged two-row fit can only be replaced wholesale. Recovery
            # uses its count and grid, never its confidence or outline boxes.
            from .alternative import _merged
            registered["deferred"] = _merged(DetectionResult(candidates, final_grid), image_bgr.shape)
        if registered and registered.get("deferred"):
            candidates = _consolidate_grid_candidates(candidates, final_grid)
        else:
            candidates = self.finalize_compositions(image_bgr, candidates, final_grid)
        if final_grid is not None and final_grid.lattice is not None and candidates:
            # The machine only cuts 5x5 squares. A detection that sits off the
            # panel grid and whose box is a thin rectangle, not a square, is a
            # fabric-edge/bed sliver (the grey right margin), never a panel. It
            # could only ever be an invalid oblong cut, so it is dropped here and
            # the final result shows squares only. An in-grid motif, even a tall
            # one assigned to its cell, is always kept.
            from .logical_layout import layout_from_panel_grid
            panel_layout = layout_from_panel_grid([], final_grid)
            def _is_panel(candidate):
                x, y = candidate.layout_center_px or candidate.center_px
                col, row = panel_layout.coordinates(x, y)
                on_grid = (-.5 <= col <= final_grid.columns-.5
                           and -.5 <= row <= final_grid.rows-.5)
                bw, bh = candidate.bounding_box_px[2], candidate.bounding_box_px[3]
                square_like = min(bw, bh) >= .5*max(bw, bh)
                return on_grid or square_like
            kept = tuple(c for c in candidates if _is_panel(c))
            if len(kept) != len(candidates):
                self._grid_notes.append('Discarded off-grid edge slivers that cannot form a square cut')
                candidates = kept
        if illumination is not None:
            first,last=illumination['affected_y_px']
            candidates=tuple(replace(c,review_reasons=tuple(dict.fromkeys((*c.review_reasons,
                'Illumination compensation used; check artwork in the shadowed band'))))
                if c.bounding_box_px[1] <= last and c.bounding_box_px[1]+c.bounding_box_px[3] >= first else c
                for c in candidates)
        if settings.layout_mode == "auto" and final_grid is None:
            candidates = tuple(replace(c, review_reasons=tuple(dict.fromkeys(
                (*c.review_reasons, "No reliable panel layout; check which regions form each composition"))))
                for c in candidates)
        timings['final_review'] = perf_counter()-phase
        timings['total'] = perf_counter()-started
        self.last_diagnostics = {
            "identity": identity,
            "result_sha256": result_identity(candidates, final_grid),
            "timings_seconds": timings,
            "detector_revision": DETECTOR_REVISION,
            "image_size_px": [image_bgr.shape[1], image_bgr.shape[0]],
            "settings": asdict(settings),
            "reference_status": self.reference_status,
            "reference_applied": matched_reference,
            "fabric_status": evidence.reason if evidence is not None else "No fabric mask",
            "analysis_bounds_px": analysis_bounds,
            "grid": asdict(final_grid) if final_grid is not None else None,
            "grid_notes": list(self._grid_notes),
            "layout_needs_review": review_layout,
            "scene_profile": scene,
            "illumination": illumination,
            "analysis_policy": asdict(POLICY) if settings.adaptive_planning else None,
            "detection_plans": self._plans,
            "candidates_before_cleanup": len(result.candidates),
            "candidates_after_cleanup": len(candidates),
            "compositions_needing_extent_review": sum(bool(c.review_reasons) for c in candidates),
        }
        return DetectionResult(candidates, final_grid)

    def _check_frame_ownership(self, image, settings, current, sparse):
        from .printed_partition import infer_ruled_partition
        from .logical_layout import layout_from_panel_grid
        panel = infer_ruled_partition(image)
        if panel is None:
            return None
        old = current.panel_grid
        measured = source_grid(panel)
        if old is not None:
            if (old.columns, old.rows) != (measured.columns, measured.rows):
                if not sparse or old.columns > measured.columns or old.rows > measured.rows:
                    return None
            else:
                a = layout_from_panel_grid([], old)
                b = layout_from_panel_grid([], measured)
                offsets = [np.subtract(a.position(c,r), b.position(c,r)) for c,r,_ in old.cells()]
                pitch = min(np.median(np.diff(old.x_lines_px)), np.median(np.diff(old.y_lines_px)))
                shift = np.linalg.norm(np.median(offsets, axis=0))
                if not .12*pitch < shift < .5*pitch:
                    return None
        return self._detect_printed_partition(image, settings, panel=panel)

    def _detect_printed_partition(self,image,settings,*,panel=None):
        """Let independently observed divisions establish composition ownership.

        A cell's detached accessories are read together, not voted into a
        different lattice by their individual object centres. Missing foreground
        is uncertainty, not evidence for deleting an entire row or column.
        """
        from .printed_partition import infer_printed_partition
        from .printed_composition import segment_printed_composition
        if panel is None:
            panel = infer_printed_partition(image)
        if panel is None:
            return None
        # Ownership at a printed division is revisable: a single connected
        # illustration may span two sections. Do not crop it into two animals.
        whole = self._detect_once(panel.image,replace(settings,
            merge_distance_px_x=0.,merge_distance_px_y=0.))
        dx = float(np.median(np.diff(panel.grid.x_lines_px)))
        dy = float(np.median(np.diff(panel.grid.y_lines_px)))
        def spans(c):
            x,y,w,h = c.bounding_box_px
            return ((1.35*dy < h < 2.4*dy and w < .95*dx)
                    or (1.35*dx < w < 2.4*dx and h < .95*dy))
        spanning = [c for c in whole if spans(c)]
        strict = (self._detect_once(panel.image,replace(settings,
            sensitivity=max(0,settings.sensitivity-15),merge_distance_px_x=0.,merge_distance_px_y=0.))
            if spanning else [])
        def agrees(a,b):
            ax,ay,aw,ah = a.bounding_box_px;bx,by,bw,bh = b.bounding_box_px
            overlap = max(0,min(ax+aw,bx+bw)-max(ax,bx))*max(0,min(ay+ah,by+bh)-max(ay,by))
            return overlap/max(1,aw*ah+bw*bh-overlap) >= .60
        if any(spans(b) and agrees(a,b) for a in spanning for b in strict):
            self._plans.append({'stage':'independent_printed_partition','accepted':False,
                                'reason':'Connected artwork spans printed sections'})
            return None
        candidates = []
        blank_rows = tuple(item['row'] for item in panel.partition_evidence.get('blank_margin_rows', ()))
        for c,r,(x,y,w,h) in panel.grid.cells():
            if r in blank_rows:
                continue
            # A division establishes ownership, never an irreversible crop.
            # Keep context so tails, ears and accessories close to a seam are
            # available even when the measured border has a few pixels' error.
            pad = max(3,round(min(w,h)*.04))
            left,top = max(0,x-pad),max(0,y-pad)
            right,bottom = min(panel.image.shape[1],x+w+pad),min(panel.image.shape[0],y+h+pad)
            crop = panel.image[top:bottom,left:right]
            if min(crop.shape[:2]) < 8:
                continue
            core = (max(0,x-left),max(0,y-top),min(right-left,x+w-left),min(bottom-top,y+h-top))
            analysed = segment_printed_composition(crop,core)
            if analysed is not None:
                bounds=analysed['box']
                bx,by,bw,bh=bounds
                corners=project_points([(left+bx,top+by),(left+bx+bw,top+by),
                    (left+bx+bw,top+by+bh),(left+bx,top+by+bh)],panel.to_source)
                x0,y0=np.floor(corners.min(axis=0)).astype(int)
                x1,y1=np.ceil(corners.max(axis=0)).astype(int)
                anchor=project_points([((panel.grid.x_lines_px[c]+panel.grid.x_lines_px[c+1])/2,
                    (panel.grid.y_lines_px[r]+panel.grid.y_lines_px[r+1])/2)],panel.to_source)[0]
                support=_project_support_boxes(analysed['support_contours'],panel.to_source,(left,top))
                candidates.append(MotifCandidate(((x0+x1)/2,(y0+y1)/2),
                    (int(x0),int(y0),int(x1-x0),int(y1-y0)),analysed['score'],
                    max(1,round(analysed['area']*cv2.contourArea(corners.astype(np.float32))/max(1,bw*bh))),
                    tuple(anchor),analysed['issues'],extent_checked=True,
                    artwork_extent_uncertain=analysed['extent_uncertain'],
                    artwork_support_boxes_px=tuple(support)))
                continue
            component_fraction = (.002 if panel.partition_evidence['method'] == 'sustained_printed_colour' else 0.)
            analysed = segment_zone(crop,max(20,settings.minimum_area_px*.25),
                core,preserve_detached=True,
                minimum_component_fraction=component_fraction)
            if analysed is None and component_fraction:
                # Pale line drawings may consist of several small connected
                # parts. A failed denoising pass must not erase that section.
                analysed = segment_zone(crop,max(20,settings.minimum_area_px*.25),
                    core,preserve_detached=True)
            compensated = False
            if analysed is None and panel.partition_evidence['method'] == 'sustained_printed_frames':
                gain = min(1.6,220./max(1.,float(np.median(cv2.cvtColor(crop,cv2.COLOR_BGR2GRAY)))))
                if gain > 1.10:
                    illuminated = np.clip(crop.astype(np.float32)*gain,0,255).astype(np.uint8)
                    analysed = segment_zone(illuminated,max(20,settings.minimum_area_px*.25),
                        core,preserve_detached=True)
                    compensated = analysed is not None
            if analysed is None:
                continue
            bounds = analysed['box']
            if panel.partition_evidence['method'] == 'sustained_printed_frames':
                from .printed_partition import include_faint_ink
                bounds = include_faint_ink(crop,bounds,core_bounds=core)
            bx,by,bw,bh = bounds
            corners = project_points([(left+bx,top+by),(left+bx+bw,top+by),
                                      (left+bx+bw,top+by+bh),(left+bx,top+by+bh)],panel.to_source)
            x0,y0 = np.floor(corners.min(axis=0)).astype(int)
            x1,y1 = np.ceil(corners.max(axis=0)).astype(int)
            anchor = project_points([((panel.grid.x_lines_px[c]+panel.grid.x_lines_px[c+1])/2,
                                      (panel.grid.y_lines_px[r]+panel.grid.y_lines_px[r+1])/2)],panel.to_source)[0]
            issues = analysed['issues']
            if compensated:
                issues = (*issues,'Local illumination compensation used; check faint details')
            candidates.append(MotifCandidate(((x0+x1)/2,(y0+y1)/2),(int(x0),int(y0),int(x1-x0),int(y1-y0)),
                analysed['score'],max(1,round(analysed['area']*
                    cv2.contourArea(corners.astype(np.float32))/max(1,bw*bh))),tuple(anchor),
                issues))
        complete_cells=sum(x>=-2 and y>=-2 and x+w<=panel.image.shape[1]+2 and y+h<=panel.image.shape[0]+2
            for _,r,(x,y,w,h) in panel.grid.cells() if r not in blank_rows)
        if len(candidates) < max(1,complete_cells)*.80:
            return None
        measured = source_grid(panel)
        if panel.partition_evidence['method'] == 'observed_frame_intersections':
            # Repeated lines alone cannot replace an existing detection. Demand
            # independent foreground near the interior of every measured cell.
            if len(candidates) != measured.rows * measured.columns:
                return None
            dx = .27 * np.median(np.diff(measured.x_lines_px))
            dy = .27 * np.median(np.diff(measured.y_lines_px))
            for candidate in candidates:
                cx, cy = candidate.layout_center_px
                if not any(x < cx+dx and x+w > cx-dx and y < cy+dy and y+h > cy-dy
                           and w*h > dx*dy*.08 for x,y,w,h in candidate.artwork_support_boxes_px):
                    return None
        self._plans.append({'stage':'independent_printed_partition',**panel.partition_evidence,
                            'columns':panel.grid.columns,'rows':panel.grid.rows,
                            'segmented_cells':len(candidates)})
        self._grid_notes.append('Two-scale printed divisions define complete composition ownership')
        return DetectionResult(tuple(candidates),measured,blank_rows)

    def _compare_whole_layout(self,image,settings,current):
        """Compare source-wide ink groups, including unresolved or extra parts."""
        from .ink_lattice import infer_ink_lattice
        from .camera_panel import infer_fabric_partition
        grid=current.panel_grid
        proposal=infer_ink_lattice(image)
        if proposal is not None:
            candidate_grid,groups,support,ink=proposal
            whole=tuple(MotifCandidate((x+w/2,y+h/2),(x,y,w,h),candidate_grid.confidence,area,anchor)
                for (x,y,w,h),area,anchor in groups)
            trusted=tuple(c for c in current.candidates if grid is not None and not any(
                'neighbouring cell' in reason or 'check ownership' in reason
                for reason in c.review_reasons))
            before=preservation(trusted,whole,ink)
            reverse=preservation(whole,current.candidates,ink)
            improvement=(grid is None or len(current.candidates)!=len(whole)
                or (reverse is not None and not reverse['approved']))
            accepted=improvement and (before is None or before['approved'])
            added_cells_supported = None
            if (accepted and grid is not None and grid.source in ('visual','camera','seam_consensus','reference')
                    and len(whole)>len(current.candidates)
                    and (grid.columns,grid.rows)==(candidate_grid.columns,candidate_grid.rows)
                    and grid_distance(grid,candidate_grid)<.15):
                from .logical_layout import layout_from_panel_grid
                layout = layout_from_panel_grid([],grid)
                def cell(candidate):
                    c,r = layout.coordinates(*(candidate.layout_center_px or candidate.center_px))
                    return int(np.floor(c+.5)),int(np.floor(r+.5))
                occupied = {cell(c) for c in current.candidates}
                added = {cell(c) for c in whole}-occupied
                # A uniform printed tile is stable ink at several global
                # thresholds too. A previously empty cell needs local evidence
                # before such a rectangle becomes a detected composition.
                local = self.detect_in_grid(image,settings,grid,cell_filter=added) if added else []
                added_cells_supported = added <= {cell(c) for c in local}
                accepted = accepted and added_cells_supported
            self._plans.append({'stage':'whole_layout_comparison','accepted':accepted,
                'existing_content_preserved':before,'proposal_already_preserved':reverse,
                'added_printed_cells_locally_supported':added_cells_supported,**support})
            if accepted:return DetectionResult(whole,candidate_grid),True
        # Colour-panel evidence is measured even if the camera proposal failed.
        # A complete established layout remains intact; this recovers fragments.
        printed=infer_fabric_partition(image)
        if printed is not None:
            candidate_grid,support=printed
            if grid is not None:
                if ((grid.columns,grid.rows)==(candidate_grid.columns,candidate_grid.rows)
                        and (len(current.candidates)==grid.columns*grid.rows or
                             grid.source in ('visual','camera','seam_consensus') and grid_distance(grid,candidate_grid)<.08)):
                    return current,False
                pitch_x=float(np.median(np.diff(grid.x_lines_px)));pitch_y=float(np.median(np.diff(grid.y_lines_px)))
                if any(c.bounding_box_px[2]>pitch_x*1.35 or c.bounding_box_px[3]>pitch_y*1.35 for c in current.candidates):
                    return current,False
            whole=tuple(self.detect_in_grid(image,settings,candidate_grid,preserve_detached=True))
            evidence=grid_evidence(image,candidate_grid,whole)
            accepted=(len(whole)==candidate_grid.columns*candidate_grid.rows
                and evidence['occupied_fraction']>=.90 and evidence['unique_assignment_fraction']>=.90)
            retained_complete = None
            if (grid is not None and grid.source in ('visual','camera','reference','seam_consensus')
                    and len(current.candidates)==grid.columns*grid.rows
                    and all(.8 <= np.median(np.diff(proposed))/np.median(np.diff(existing)) <= 1.2
                            for existing,proposed in ((grid.x_lines_px,candidate_grid.x_lines_px),
                                                      (grid.y_lines_px,candidate_grid.y_lines_px)))):
                # A new extraction cannot erase a known complete row merely
                # because shadow weakens its seams in the original view.
                retained_complete = all(max((
                    max(0,min(x+w,bx+bw)-max(x,bx))*max(0,min(y+h,by+bh)-max(y,by))/max(1,w*h)
                    for c in whole for bx,by,bw,bh in [c.bounding_box_px]),default=0.)>=.85
                    for before in current.candidates for x,y,w,h in [before.bounding_box_px])
                accepted = accepted and retained_complete
            self._plans.append({'stage':'sustained_fabric_recovery','accepted':accepted,
                                'complete_layout_bounds_preserved':retained_complete,**support,**evidence})
            if accepted:return DetectionResult(whole,candidate_grid),True
        return current,False

    def _coordinate_appearance(self, image, settings, current, fabric_mask=None):
        """Compare geometry with its own artwork evidence before materializing cuts.

        Whole-composition analysis is a bounded second pass. It cannot change
        the global ownership/extent validation shared by all routes.
        """
        grid=current.panel_grid
        content_mask=foreground_mask(image)
        original_compositions=current.candidates
        def preservation_reference(proposal):
            # A provisional extraction can itself join neighbours or background.
            # Certify its groups only with unique, complete spatial assignments.
            if len(original_compositions)==proposal.columns*proposal.rows:
                support=grid_evidence(image,proposal,original_compositions)
                if (support['occupied_fraction']>=.85 and support['aligned_fraction']>=.70
                        and support['unique_assignment_fraction']>=.85
                        and support['outside_fraction']<=.10):return original_compositions
            ih,iw=image.shape[:2]
            def ink_at_source_edge(candidate):
                if candidate.source_incomplete:return True
                if content_mask is None:return False
                x,y,w,h=candidate.bounding_box_px
                # Provisional cell boxes may touch the frame simply because
                # they contain bed texture. Require cloth ink at that edge.
                return bool((x<=0 and np.any(content_mask[max(0,y):min(ih,y+h),:2]))
                    or (y<=0 and np.any(content_mask[:2,max(0,x):min(iw,x+w)]))
                    or (x+w>=iw and np.any(content_mask[max(0,y):min(ih,y+h),-2:]))
                    or (y+h>=ih and np.any(content_mask[-2:,max(0,x):min(iw,x+w)])))
            return tuple(c for c in original_compositions if ink_at_source_edge(c))
        measures=grid_evidence(image,grid,current.candidates) if grid else None
        complete=bool(measures and measures['occupied_fraction'] >= .85
                      and measures['aligned_fraction'] >= .70
                      and measures['unique_assignment_fraction'] >= .85)
        # Filling a provisional grid is not independent proof of its geometry.
        # Keep established light/chroma routing, but allow shared-background
        # evidence to challenge an otherwise self-confirming coarse partition.
        corroborated=bool(complete and grid.source in ('pattern','observations'))
        shared_image=image
        def shared_geometry():
            nonlocal shared_image
            proposal=infer_contrast_geometry(image,channel='shared_background')
            if proposal is not None:return proposal
            if fabric_mask is None or not np.any(fabric_mask):return None
            x,y,w,h=cv2.boundingRect(fabric_mask)
            def from_view(view):
                geometry=infer_contrast_geometry(view[y:y+h,x:x+w],channel='shared_background')
                if geometry is None:return None
                regions=tuple(replace(r,center_px=(r.center_px[0]+x,r.center_px[1]+y),
                    bounding_box_px=(r.bounding_box_px[0]+x,r.bounding_box_px[1]+y,
                                     *r.bounding_box_px[2:])) for r in geometry.regions)
                return replace(geometry,grid=translate_grid(geometry.grid,x,y),regions=regions)
            proposal=from_view(image)
            if proposal is not None:return proposal
            if illumination_view(image,fabric_mask) is None:return None
            # Two independent neighbourhood sizes must recover the same lattice.
            # This analysis view changes neither displayed pixels nor calibration.
            gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY).astype(np.float32)
            readings=[]
            for fraction in (.15,.20):
                size=round(min(h,w)*fraction)|1
                field=cv2.morphologyEx(gray,cv2.MORPH_CLOSE,np.ones((size,size),np.uint8))
                field=cv2.GaussianBlur(field,(0,0),min(h,w)*.025)
                target=np.percentile(field[fabric_mask>0],85)
                gain=np.clip(target/np.maximum(field,30),.75,1.8)
                view=np.clip(image.astype(np.float32)*gain[:,:,None],0,255).astype(np.uint8)
                geometry=from_view(view)
                if geometry is None:return None
                readings.append((geometry,view))
            if grid_distance(readings[0][0].grid,readings[1][0].grid)>=.10:return None
            shared_image=readings[0][1]
            self._plans.append({'stage':'spatial_illumination_geometry','agreement':True})
            return readings[0][0]
        geometries=[]
        dark=infer_contrast_geometry(image)
        if dark is not None: geometries.append(dark)
        # Spend extra work on unresolved scenes, regardless of mean brightness.
        # Dark-on-dark can carry colour evidence even without a useful L contrast.
        if not complete and dark is None:
            for channel in ('light','chroma'):
                proposal=infer_contrast_geometry(image,channel=channel)
                if proposal is not None: geometries.append(proposal)
        # A filled grid must also account for monochrome and coloured ink.
        # A second channel may otherwise confirm only decoration, not text.
        fixed_guides=bool(complete and grid.source in ('manual','visual','camera','reference'))
        if (content_mask is not None and not fixed_guides) or (not corroborated and not geometries):
            proposal=shared_geometry()
            if proposal is not None: geometries.append(proposal)
        if not geometries:
            self._plans.append({'stage':'contrast_geometry','accepted':False,
                                'reason':'No agreement across appearance scales and thresholds'})
            return current,False
        proposals=[('current',grid)]
        evidence={'current':current.candidates}
        by_name={}
        for geometry in geometries:
            name=geometry.diagnostics['channel']
            proposals.append((name,geometry.grid));by_name[name]=geometry
            evidence[name]=tuple(MotifCandidate(r.center_px,r.bounding_box_px,r.score,r.area_px)
                                 for r in geometry.regions)
        # A grid backed by whole compositions can contradict a competing geometry.
        # Camera/seam grids remain proposals: their local extractions are not
        # independent proof that the partition itself is correct.
        stable=('current',) if grid and grid.source in ('pattern','observations') else ()
        selected,rows=choose_grid(image,proposals,current.candidates,
                                 stable_routes=(*stable,*by_name),route_evidence=evidence)
        local_probes={};failed_probes=set()
        # A filled camera grid still needs independent ownership checks: its
        # extra cells may just contain detached accessories of larger motifs.
        if not corroborated and not stable:
            def needs_ownership(row,geometry):
                return ((selected!=row['route'] or row['route']=='shared_background') and row['eligible'] and geometry.grid.confidence>=.80
                        and row['occupied_fraction']>=.85 and row['aligned_fraction']>=.65
                        and row['unique_assignment_fraction']>=.65
                        and (row['unique_assignment_fraction']<.85 or row['route']=='shared_background'))
            if 'shared_background' not in by_name and any(
                    needs_ownership(r,by_name[r['route']]) for r in rows if r['route'] in by_name):
                shared=shared_geometry()
                if shared is not None:
                    by_name['shared_background']=shared
                    proposals.append(('shared_background',shared.grid))
                    evidence['shared_background']=tuple(MotifCandidate(
                        r.center_px,r.bounding_box_px,r.score,r.area_px) for r in shared.regions)
                    selected,rows=choose_grid(image,proposals,current.candidates,
                        stable_routes=(*stable,*by_name),route_evidence=evidence)
            # Check recovery against every independent appearance reading, not
            # only the fragments that happened to propose its own partition.
            # Background-like readings outside their own proposed field cannot
            # certify composition extents or veto a coherent all-ink reading.
            trusted_routes={r['route'] for r in rows if r['eligible'] and r['outside_fraction']<=.10}
            regions=tuple(r for name,g in by_name.items() if name in trusted_routes for r in g.regions)
            for name,geometry in by_name.items():
                row=next(r for r in rows if r['route']==name)
                # Several nearby components may belong to one composition.
                # Only recheck a repeated, mostly aligned hypothesis with a
                # limited number of duplicate owners; never collapse a second
                # complete lattice of distinct figures into the first one.
                if not needs_ownership(row,geometry):
                    continue
                model=((geometry.diagnostics['background_lab'],geometry.diagnostics['background_noise_lab'])
                       if name=='shared_background' else None)
                local=self.detect_in_grid(shared_image if name=='shared_background' else image,
                                          settings,geometry.grid,background_model=model)
                support=grid_evidence(image,geometry.grid,local)
                retained=[]
                for region in regions:
                    x,y,w,h=region.bounding_box_px
                    retained.append(max((max(0,min(x+w,bx+bw)-max(x,bx))*
                                         max(0,min(y+h,by+bh)-max(y,by))/max(1,w*h)
                                         for c in local for bx,by,bw,bh in [c.bounding_box_px]),default=0.))
                coverage=float(np.mean(np.array(retained)>=.85)) if retained else 0.
                accepted=(support['occupied_fraction']>=.85 and support['aligned_fraction']>=.85
                          and support['unique_assignment_fraction']>=.85 and coverage>=.90)
                preserved=preservation(preservation_reference(geometry.grid),local,content_mask)
                if preserved is not None:
                    accepted=accepted and preserved['approved']
                self._plans.append({'stage':'appearance_ownership_recheck','route':name,
                                    'initial_evidence_count':len(evidence[name]),
                                    'retained_regions_fraction':coverage,'corroborated':accepted,
                                    'content_preservation':preserved,**support})
                if accepted:
                    evidence[name]=tuple(local);local_probes[name]=local
                else:
                    failed_probes.add(name)
            if local_probes:
                rejected=[dict(r,eligible=False,rejection_reason=
                               'Local ownership did not preserve independent appearance evidence')
                          for r in rows if r['route'] in failed_probes]
                selected,rows=choose_grid(image,[(n,g) for n,g in proposals if n not in failed_probes],current.candidates,
                                         stable_routes=(*stable,*by_name),route_evidence=evidence)
                rows.extend(rejected)
        self._plans.append({'stage':'joint_appearance','selected_route':selected,
                            'hypotheses':rows,'scene_resolved_before_refinement':complete})
        if (selected=='current' and grid is not None and measures['occupied_fraction']<.85
                and any(not r['eligible'] and (r['columns'],r['rows'])!=(grid.columns,grid.rows)
                        for r in rows)):
            grid=replace(grid,review_reasons=tuple(dict.fromkeys((*grid.review_reasons,
                'Sparse composition layout; verify missing positions'))))
            current=DetectionResult(current.candidates,grid)
        if any(r['route']==selected and r.get('competing_routes') for r in rows):
            self._ambiguous_grids.append(dict(proposals)[selected])
        recovered=False
        for name,geometry in by_name.items():
            proposal=geometry.grid
            same=bool(grid and (grid.columns,grid.rows)==(proposal.columns,proposal.rows)
                      and max(np.max(abs(np.array(grid.x_lines_px)-proposal.x_lines_px)),
                              np.max(abs(np.array(grid.y_lines_px)-proposal.y_lines_px)))
                      < min(np.median(np.diff(proposal.x_lines_px)),
                            np.median(np.diff(proposal.y_lines_px)))*.15)
            independent_support = grid_evidence(image, proposal, evidence[name])
            if (same and complete and selected in ('current', name)
                    and grid_distance(grid, proposal) < .08
                    and independent_support['occupied_fraction'] >= .85
                    and independent_support['aligned_fraction'] >= .80
                    and independent_support['unique_assignment_fraction'] >= .80):
                unresolved = [g for g in self._ambiguous_grids if grid_distance(grid, g) >= .08]
                if len(unresolved) != len(self._ambiguous_grids):
                    self._plans.append({'stage': 'layout_ambiguity_resolved', 'route': name,
                                        'reason': 'Independent appearance agrees with selected spacing and phase'})
                self._ambiguous_grids = unresolved
            accepted=False
            visible=sum(_inside_fabric(c,fabric_mask) for c in current.candidates)
            missing_support=(geometry.diagnostics['occupancy'] >
                             visible/(proposal.columns*proposal.rows)+.02)
            refine_agreement=(same and missing_support and selected in ('current',name))
            ownership_agrees=(same and name=='shared_background' and name in local_probes
                              and selected in ('current',name))
            if name not in failed_probes and (refine_agreement or ownership_agrees or
                    (selected==name and (not (same and complete) or name in local_probes))):
                background_model=((geometry.diagnostics['background_lab'],geometry.diagnostics['background_noise_lab'])
                                  if name=='shared_background' else None)
                if refine_agreement and name not in local_probes:
                    retained=[c for c in current.candidates if _inside_fabric(c,fabric_mask)]
                    occupied={(col,row) for col,row,(x,y,w,h) in proposal.cells()
                              if any(x<=c.center_px[0]<x+w and y<=c.center_px[1]<y+h for c in retained)}
                    doubtful={(col,row) for col,row,_ in proposal.cells()}-occupied
                    local=retained+self.detect_in_grid(image,settings,proposal,cell_filter=doubtful,
                                                       background_model=background_model)
                    self._plans.append({'stage':'local_recheck','cells':[list(c) for c in sorted(doubtful)],
                                        'reason':'Appearance support disagrees with provisional fabric mask or missing extraction'})
                else:
                    local=(local_probes[name] if name in local_probes else
                           self.detect_in_grid(shared_image if name=='shared_background' else image,
                                               settings,proposal,background_model=background_model))
                support=grid_evidence(image,proposal,local)
                # Do not certify a repeated texture merely for fitting a lattice.
                preserved=preservation(preservation_reference(proposal),local,content_mask)
                self._plans.append({'stage':'composition_content_preservation','route':name,
                                    'evidence':preserved})
                if (support['occupied_fraction'] >= .85 and support['aligned_fraction'] >= .65
                        and (preserved is None or preserved['approved'])):
                    current=DetectionResult(tuple(local),proposal)
                    recovered=accepted=True
                    self._grid_notes.append('Joint '+name+' evidence corroborated by whole-composition analysis')
            self._plans.append({'stage':'contrast_geometry',**geometry.diagnostics,
                                'columns':proposal.columns,'rows':proposal.rows,
                                'accepted':accepted,'existing_geometry_agrees':same})
        return current,recovered

    def detect_with_guides(self, image, settings, grid):
        """Same confirmed-guide contract for interactive and background jobs."""
        started = perf_counter()
        if grid.source in {'pattern', 'camera', 'reference', 'fabric', 'printed'}:
            settings = replace(settings, layout_mode='auto')
            result = self._detect_primary(image, settings)
            candidates = result.candidates
            identity = run_identity(image, self.bed_reference, asdict(settings),
                                    route='confirmed_guides_reanalysis', guides=asdict(grid))
        else:
            self._plans = []
            self._grid_notes = []
            self._progress('Analysing confirmed panel guides')
            candidates = self.detect_in_grid(image, settings, grid)
            candidates = self.reconcile_grid_artwork(image, settings, grid, candidates)
            candidates = self.finalize_compositions(image, candidates, grid)
            identity = run_identity(image, None, asdict(settings),
                                    route='confirmed_guides', guides=asdict(grid))
            self.last_diagnostics = {
                'detector_revision': DETECTOR_REVISION, 'reference_applied': False,
                'reference_status': 'Not used for detection inside confirmed panel guides',
                'fabric_status': 'Confirmed panel guides used', 'settings': asdict(settings),
                'detection_plans': self._plans, 'grid_notes': self._grid_notes,
            }
        self.last_diagnostics.update(identity=identity, grid=asdict(grid),
            result_sha256=result_identity(candidates, grid), candidates_after_cleanup=len(candidates),
            timings_seconds={**self.last_diagnostics.get('timings_seconds', {}),
                             'total': perf_counter()-started})
        return DetectionResult(tuple(candidates), grid)

    def finalize_compositions(self, image_bgr, candidates, grid):
        """Every automatic/manual grid uses one ownership and review contract."""
        candidates = tuple(candidates)
        if grid is not None:
            candidates = _consolidate_grid_candidates(candidates, grid)
            if grid.source in ('manual','camera','reference','visual','seam_consensus'):
                candidates=self._review_observed_outlines(image_bgr,candidates,grid)
            issues = grid.review_reasons
            if grid.confidence < .78 and grid.source != "manual":
                issues = (*issues, "Panel layout is uncertain; check composition ownership")
            if issues:
                candidates = tuple(replace(c, review_reasons=tuple(dict.fromkeys(
                    (*c.review_reasons, *issues)))) for c in candidates)
        return review_extents(image_bgr, candidates, grid)

    def _review_observed_outlines(self,image,candidates,grid):
        """Use the same outline evidence in automatic and confirmed sections.

        This changes confidence only: existing conservative boxes, ownership,
        counts and guide positions are retained. Each local check is bounded.
        """
        if grid.confidence<.78 and grid.source!='manual':return candidates
        from .logical_layout import LayoutObservation,layout_from_panel_grid
        from .printed_composition import segment_printed_composition
        observations=[LayoutObservation(i,c.center_px,c.bounding_box_px,c.layout_center_px)
                      for i,c in enumerate(candidates)]
        layout=layout_from_panel_grid(observations,grid)
        matches={m.detection_id:m for m in layout.matches}

        def review_cell(item):
            i, c = item
            match=matches.get(i)
            if (c.extent_checked or match is None or match.status!='matched' or match.review_reason
                    or match.column is None or match.row is None):
                return c
            polygon=np.float32(layout.cell_polygon(match.column,match.row))
            if cv2.contourArea(polygon)<=1. or not cv2.isContourConvex(polygon):
                return c
            width=max(np.linalg.norm(polygon[1]-polygon[0]),np.linalg.norm(polygon[2]-polygon[3]))
            height=max(np.linalg.norm(polygon[3]-polygon[0]),np.linalg.norm(polygon[2]-polygon[1]))
            factor=min(1.,(POLICY.max_region_side-16)/max(width,height))
            width,height=max(12,round(width*factor)),max(12,round(height*factor))
            pad=max(3,round(min(width,height)*.04))
            target=np.float32([(pad,pad),(pad+width,pad),(pad+width,pad+height),(pad,pad+height)])
            transform=cv2.getPerspectiveTransform(polygon,target)
            if self.confirm_only:
                # Only the support touching the source boundary can veto an
                # otherwise valid confirmation. Bound every possible support
                # pixel by the full padded crop. Still run review_extents below.
                u, v = width + 2*pad, height + 2*pad
                corners = np.array([(0,0,1), (u,0,1), (u,v,1), (0,v,1)])
                projected = corners @ np.linalg.inv(transform).T
                if np.all(projected[:, 2] > 1e-8):
                    bounds = projected[:, :2] / projected[:, 2:]
                    if np.all(bounds > 2) and np.all(bounds < np.array(image.shape[1::-1])-2):
                        return c
            crop=cv2.warpPerspective(image,transform,(width+2*pad,height+2*pad),borderValue=(24,24,24))
            analysed=segment_printed_composition(crop,(pad,pad,pad+width,pad+height))
            issues=list(c.review_reasons)
            support=() if analysed is None else _project_support_boxes(analysed['support_contours'],np.linalg.inv(transform))
            uncertain=analysed is None or analysed['extent_uncertain']
            if analysed is not None:
                x,y,w,h=c.bounding_box_px
                prior=project_points([(x,y),(x+w,y),(x+w,y+h),(x,y+h)],transform)
                ax,ay,aw,ah=analysed['box']
                extent=(ax,ay,ax+aw,ay+ah)
                old=(*prior.min(axis=0),*prior.max(axis=0))
                uncertain|=max(abs(a-b) for a,b in zip(extent,old))>min(width,height)*.04
                issues.extend(analysed['issues'])
            if uncertain:issues.append('Artwork outline is uncertain; check faint details and background')
            return replace(c,extent_checked=True,artwork_extent_uncertain=bool(uncertain),
                artwork_support_boxes_px=support,review_reasons=tuple(dict.fromkeys(issues)))

        if self.parallel_outlines and len(candidates) >= 6 and cv2.getNumThreads() > 1:
            # Only independent crops run concurrently. Preserve input order and
            # keep memory bounded to two cells even on larger workstations.
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2) as pool:
                reviewed = tuple(pool.map(review_cell, enumerate(candidates)))
        else:
            reviewed = tuple(map(review_cell, enumerate(candidates)))
        checked = sum(a is not b for a, b in zip(candidates, reviewed))
        if checked:
            self._plans=getattr(self,'_plans',[])
            self._plans.append({'stage':'outline_confidence','source':grid.source,
                'analysed_cells':checked,'max_region_side':POLICY.max_region_side,
                'uncertain_outlines':sum(c.artwork_extent_uncertain for c in reviewed)})
        return tuple(reviewed)

    def detect(
        self, image_bgr: np.ndarray, settings: DetectorSettings
    ) -> list[MotifCandidate]:
        return list(self.detect_with_layout(image_bgr, settings).candidates)

    def _camera_candidates(self, panel, settings):
        """Analyse a provisional camera grid once; keep source coordinates."""
        corners = project_points([(0,0), (panel.image.shape[1],0),
                                  (panel.image.shape[1],panel.image.shape[0]),
                                  (0,panel.image.shape[0])], panel.to_source)
        area_scale = panel.image.shape[0]*panel.image.shape[1] / cv2.contourArea(corners.astype(np.float32))
        local_settings = replace(settings, minimum_area_px=max(1, int(settings.minimum_area_px*area_scale)))
        local = self.detect_in_grid(panel.image, local_settings, panel.grid, region_segmentation=True)
        mapped = []
        for item in local:
            x, y, w, h = item.bounding_box_px
            bounds = project_points([(x,y),(x+w,y),(x+w,y+h),(x,y+h)], panel.to_source)
            left, top = np.floor(bounds.min(axis=0)).astype(int)
            right, bottom = np.ceil(bounds.max(axis=0)).astype(int)
            center = project_points([item.center_px], panel.to_source)[0]
            mapped.append(MotifCandidate(tuple(float(v) for v in center),
                                         (int(left),int(top),int(right-left),int(bottom-top)),
                                         item.score, int(item.area_px/area_scale),
                                         review_reasons=item.review_reasons))
        return sorted(mapped,key=lambda c: (c.center_px[1],c.center_px[0]))

    def _detect_layout(
        self, image_bgr: np.ndarray, settings: DetectorSettings,
        *, fabric_mask: np.ndarray | None = None,
        geometry_image: np.ndarray | None = None,
    ) -> DetectionResult:
        self._validate_image(image_bgr)
        primary = [c for c in self._detect_once(image_bgr, settings) if _inside_fabric(c, fabric_mask)]
        height, width = image_bgr.shape[:2]

        layout_mode = settings.layout_mode if settings.layout_mode in {
            "auto",
            "panels",
            "free",
        } else "auto"
        pattern = (infer_repeated_artwork(image_bgr, settings.sensitivity, settings.minimum_area_px)
                   if layout_mode == "auto" else None)
        camera = infer_camera_panel(image_bgr) if layout_mode == "auto" else None
        if camera is None and geometry_image is not None and layout_mode == 'auto':
            original_camera = infer_camera_panel(geometry_image)
            # Row-wise illumination compensation can obscure diagonal seams.
            # Recover only independently corroborated boundaries in source pixels.
            if original_camera is not None and original_camera.partition_evidence:
                camera = original_camera
                self._plans.append({'stage':'original_pixel_geometry',
                                    'reason':'Illumination view lost sustained panel divisions'})
        if camera is not None and camera.partition_evidence:
            self._plans.append({'stage':'camera_partition', **camera.partition_evidence})
        camera_candidates = None
        preferred = None
        artwork_grid = None
        if layout_mode != "free":
            panel_grid = infer_panel_grid(image_bgr, primary)
            # A frame-sized proposal is weaker than independently visible
            # printed divisions. Do not let its early return hide that evidence.
            if panel_grid is not None and panel_grid.source == "automatic" and camera is not None:
                panel_grid = None
            if panel_grid is not None and pattern is not None and contradicts_artwork(panel_grid, pattern):
                self._grid_notes.append(
                    f"Rejected {panel_grid.columns}x{panel_grid.rows} panel grid: "
                    f"stable artwork supports {pattern.grid.columns}x{pattern.grid.rows}."
                )
                panel_grid = None
            if settings.adaptive_planning and layout_mode == 'auto':
                evidence_by_route={}
                if pattern is not None:
                    evidence_by_route['pattern']=tuple(MotifCandidate(
                        r.center_px or (r.bounding_box_px[0]+r.bounding_box_px[2]/2,
                                        r.bounding_box_px[1]+r.bounding_box_px[3]/2),
                        r.bounding_box_px,r.score,r.area_px) for r in pattern.regions)
                seams=infer_seam_grid(image_bgr)
                seam_candidates=None
                if seams is not None:
                    seam_candidates=self.detect_in_grid(image_bgr,settings,seams)
                    evidence_by_route['seams']=seam_candidates
                    if len(seam_candidates) < seams.columns*seams.rows*.85:
                        seams=None
                regular = _infer_regular_tile_grid(primary,width,height)
                regular_proposal = (PanelGrid.regular(width,height,*regular,confidence=.8,source='automatic')
                                    if regular is not None else None)
                if pattern is None and regular is None and 6 <= len(primary) <= 300:
                    passes = [primary]
                    for offset in (-10,10):
                        passes.append([c for c in self._detect_once(image_bgr, replace(
                            settings, sensitivity=int(np.clip(settings.sensitivity+offset,0,100))))
                            if _inside_fabric(c,fabric_mask)])
                    artwork_grid = stable_artwork_grid(passes)
                proposals = [
                    ('panels', panel_grid),
                    ('pattern', pattern.grid if pattern is not None else None),
                    ('regular', regular_proposal),
                    ('observations', artwork_grid),
                    ('camera', source_grid(camera) if camera is not None else None),
                    ('seams',seams),
                ]
                preferred, hypotheses = choose_grid(image_bgr, proposals, primary,
                    stable_routes=('pattern','observations'),route_evidence=evidence_by_route)
                # Sparse global fragments cannot alone disprove sustained printed
                # divisions. Test that disputed hypothesis locally before rejecting
                # it; never use this to merge a larger set of distinct observations.
                disputed=next((h for h in hypotheses if h['route']=='camera'
                               and not h['eligible'] and h['evidence_source']=='primary'
                               and h.get('rejection_reason','').startswith('Groups poorly aligned')
                               and h['seam_support'] >= .75),None)
                if (disputed is not None and camera is not None and camera.grid.confidence >= .85
                        and len(primary) < camera.grid.columns*camera.grid.rows*.85):
                    camera_candidates=self._camera_candidates(camera,settings)
                    support=grid_evidence(image_bgr,source_grid(camera),camera_candidates)
                    corroborated=(support['occupied_fraction'] >= .85 and
                                  support['aligned_fraction'] >= .65 and
                                  support['unique_assignment_fraction'] >= .85)
                    self._plans.append({'stage':'disputed_grid_recheck','route':'camera',
                                        'initial_evidence_count':len(primary),
                                        'local_evidence_count':len(camera_candidates),
                                        'corroborated':corroborated,**support})
                    if corroborated:
                        evidence_by_route['camera']=camera_candidates
                        preferred,hypotheses=choose_grid(image_bgr,proposals,primary,
                            stable_routes=('pattern','observations'),route_evidence=evidence_by_route)
                self._plans.append({'stage':'grid','selected_route':preferred,'hypotheses':hypotheses})
                if any(h['route']==preferred and h.get('competing_routes') for h in hypotheses):
                    # This call can analyse a fabric crop. Translate this record
                    # along with the selected result at the caller boundary.
                    self._ambiguous_grids.append(dict(proposals)[preferred])
                eligible_routes = {h['route'] for h in hypotheses if h['eligible']}
                if 'panels' not in eligible_routes: panel_grid = None
                if 'camera' not in eligible_routes: camera = None
                if 'pattern' not in eligible_routes: pattern = None
                if preferred == 'seams':
                    return DetectionResult(tuple(self.reconcile_grid_artwork(
                        image_bgr,settings,seams,seam_candidates,whole=primary)),seams)
                if preferred == 'observations':
                    self._grid_notes.append('Artwork spacing and phase agree across three thresholds; retained complete compositions')
                    return DetectionResult(tuple(primary), artwork_grid)
                if preferred in ('pattern','camera','regular'):
                    if panel_grid is not None:
                        self._grid_notes.append('Grid planner preferred '+preferred+' evidence over the panel proposal')
                    panel_grid = None
            if panel_grid is not None and (panel_grid.confidence >= 0.78 or layout_mode == "panels"):
                strict = []
                if layout_mode == "auto":
                    strict = [c for c in self._detect_once(image_bgr, replace(
                        settings, sensitivity=max(0, settings.sensitivity-10),
                    )) if _inside_fabric(c, fabric_mask)]
                    checked = extend_visual_grid(panel_grid, primary, strict, image_bgr.shape, fabric_mask)
                    if checked != panel_grid:
                        self._grid_notes.append(
                            f"Extended {panel_grid.columns}x{panel_grid.rows} visual grid to "
                            f"{checked.columns}x{checked.rows}: multiple stable outer motifs."
                        )
                    panel_grid = checked
                panel_candidates = self.detect_in_grid(
                    image_bgr, settings, panel_grid
                )
                if layout_mode == "auto":
                    complete = self.reconcile_grid_artwork(
                        image_bgr, settings, panel_grid, panel_candidates, whole=primary,
                    )
                    if len(complete) < len(panel_candidates):
                        self._grid_notes.append("Preserved whole artwork spanning adjacent cells.")
                    panel_candidates = complete
                coverage = len(panel_candidates) / max(
                    1, panel_grid.columns * panel_grid.rows
                )
                if layout_mode == "panels" or panel_grid.source == "visual" or coverage >= 0.35:
                    return DetectionResult(tuple(panel_candidates), panel_grid)

        if layout_mode == "auto":
            if pattern is not None and preferred not in ('camera','regular'):
                if settings.adaptive_planning:
                    self._plans.append({'stage':'zones','execution':'whole_compositions',
                        'image_size_px':[width,height],
                        'zones':[asdict(z) for z in plan_zones(image_bgr,pattern.grid)]})
                # Keep complete regions, including artwork crossing a cell boundary.
                # Detecting independently in each cell here would split such artwork.
                candidates = tuple(MotifCandidate((x + w / 2., y + h / 2.),
                                                   region.bounding_box_px,
                                                   region.score, region.area_px,
                                                   region.center_px)
                                   for region in pattern.regions
                                   for x, y, w, h in [region.bounding_box_px])
                return DetectionResult(tuple(sorted(candidates, key=lambda c: (c.center_px[1], c.center_px[0]))),
                                       pattern.grid)

        if layout_mode == "auto" and preferred != 'regular' and (preferred == 'camera' or _infer_regular_tile_grid(primary, width, height) is None):
            panel = camera
            if panel is not None:
                mapped=(camera_candidates if camera_candidates is not None else
                        self._camera_candidates(panel,settings))
                if len(mapped) >= panel.grid.columns * panel.grid.rows * .70:
                    return DetectionResult(tuple(mapped),source_grid(panel))

        if settings.adaptive_planning and layout_mode == 'auto' and preferred is None:
            return DetectionResult(tuple(primary))
        regular_grid = _infer_regular_tile_grid(primary, width, height)
        if regular_grid is None:
            return DetectionResult(
                tuple(sorted(primary, key=lambda item: (item.center_px[1], item.center_px[0])))
            )

        columns, rows = regular_grid
        expected_count = columns * rows
        tile_width = width / columns
        tile_height = height / rows

        # Detection and artwork extent need different evidence. A permissive
        # threshold is useful for finding pale motifs, but its outermost pixels
        # often include printed dots, seams, or shadows. Compare a family of
        # thresholds: one pass establishes that a panel is occupied, while the
        # strictest stable pass supplies the artwork bounds used for centring.
        # This is driven by inferred layout, never fixed coordinates or counts.
        sensitivity = int(np.clip(settings.sensitivity, 0, 100))
        passes: list[tuple[int, list[MotifCandidate]]] = [(sensitivity, primary)]
        for offset in (-30, -20, -15, -10, -5, 5, 10, 15, 20):
            pass_sensitivity = int(np.clip(sensitivity + offset, 0, 100))
            if any(existing == pass_sensitivity for existing, _items in passes):
                continue
            pass_settings = DetectorSettings(
                sensitivity=pass_sensitivity,
                minimum_area_px=settings.minimum_area_px,
                morphological_cleanup=settings.morphological_cleanup,
                merge_distance_px_x=settings.merge_distance_px_x,
                merge_distance_px_y=settings.merge_distance_px_y,
            )
            passes.append(
                (pass_sensitivity, [c for c in self._detect_once(image_bgr, pass_settings)
                                    if _inside_fabric(c, fabric_mask)])
            )

        def pass_quality(
            pass_entry: tuple[int, list[MotifCandidate]],
        ) -> tuple[int, int, int]:
            pass_sensitivity, pass_candidates = pass_entry
            occupied = len(
                _candidates_by_tile(
                    pass_candidates, columns, rows, width, height
                )
            )
            return (
                occupied,
                -abs(len(pass_candidates) - expected_count),
                -abs(pass_sensitivity - sensitivity),
            )

        _chosen_sensitivity, chosen = max(passes, key=pass_quality)
        chosen_cells = _candidates_by_tile(chosen, columns, rows, width, height)
        cells_by_sensitivity = {
            pass_sensitivity: _candidates_by_tile(
                pass_candidates, columns, rows, width, height
            )
            for pass_sensitivity, pass_candidates in passes
        }
        primary_cells = cells_by_sensitivity[sensitivity]

        # If the best single threshold still misses a panel, borrow that panel
        # from the nearest pass in which it was visible.
        for row in range(rows):
            for column in range(columns):
                cell = column, row
                if cell in chosen_cells:
                    continue
                alternatives = [
                    (abs(pass_sensitivity - sensitivity), pass_cells[cell])
                    for pass_sensitivity, pass_cells in cells_by_sensitivity.items()
                    if pass_cells.get(cell)
                ]
                if alternatives:
                    chosen_cells[cell] = min(alternatives, key=lambda item: item[0])[1]

        refined: list[MotifCandidate] = []
        for cell, layout_candidates in chosen_cells.items():
            layout_candidate = _consolidate_tile_candidates(
                layout_candidates, tile_width, tile_height
            )
            anchor_candidates = primary_cells.get(cell, layout_candidates)
            anchor_candidate = _consolidate_tile_candidates(
                anchor_candidates, tile_width, tile_height
            )
            reference_area = max(anchor_candidate.area_px, layout_candidate.area_px)
            _anchor_x, _anchor_y, anchor_width, anchor_height = (
                anchor_candidate.bounding_box_px
            )
            extent_options: list[tuple[int, MotifCandidate]] = []
            for pass_sensitivity, pass_cells in cells_by_sensitivity.items():
                if pass_sensitivity > sensitivity or cell not in pass_cells:
                    continue
                extent_candidate = _consolidate_tile_candidates(
                    pass_cells[cell], tile_width, tile_height
                )
                _extent_x, _extent_y, extent_width, extent_height = (
                    extent_candidate.bounding_box_px
                )
                if (
                    extent_candidate.area_px >= reference_area * 0.40
                    and extent_width >= anchor_width * 0.65
                    and extent_height >= anchor_height * 0.65
                ):
                    extent_options.append((pass_sensitivity, extent_candidate))
            extent_candidate = (
                min(extent_options, key=lambda item: item[0])[1]
                if extent_options
                else anchor_candidate
            )
            refined.append(
                MotifCandidate(
                    center_px=anchor_candidate.center_px,
                    bounding_box_px=extent_candidate.bounding_box_px,
                    score=anchor_candidate.score,
                    area_px=extent_candidate.area_px,
                )
            )
        return DetectionResult(
            tuple(sorted(refined, key=lambda item: (item.center_px[1], item.center_px[0])))
        )

    def reconcile_grid_artwork(self, image_bgr, settings, grid, candidates, *, whole=None):
        """Check cell crops against whole-image evidence without moving guides."""
        if grid.confidence < .78 or grid.lattice is not None or grid.projection is not None:
            return candidates
        whole = self._detect_once(image_bgr, settings) if whole is None else whole
        dx = float(np.median(np.diff(grid.x_lines_px)))
        dy = float(np.median(np.diff(grid.y_lines_px)))
        possible_spans = [c for c in whole
                          if (1.35*dy < c.bounding_box_px[3] < 2.4*dy and c.bounding_box_px[2] < .95*dx)
                          or (1.35*dx < c.bounding_box_px[2] < 2.4*dx and c.bounding_box_px[3] < .95*dy)]
        connected = self._detect_once(image_bgr, replace(
            settings, sensitivity=max(0, settings.sensitivity-10),
            merge_distance_px_x=0., merge_distance_px_y=0.,
        )) if possible_spans else []
        return preserve_spanning_artwork(candidates, possible_spans, connected, grid)

    def detect_in_grid(
        self,
        image_bgr: np.ndarray,
        settings: DetectorSettings,
        panel_grid: PanelGrid,
        *,
        region_segmentation: bool = False,
        cell_filter: set[tuple[int,int]] | None = None,
        background_model=None,
        preserve_detached: bool = False,
    ) -> list[MotifCandidate]:
        """Detect at most one locally separated motif inside each panel."""

        self._validate_image(image_bgr)
        image_height, image_width = image_bgr.shape[:2]
        if background_model is not None:
            compositions = shared_compositions(image_bgr, panel_grid, background_model,
                                               settings.minimum_area_px)
            if compositions is not None:
                self._plans.append({'stage':'whole_image_parts', 'components':sum(c['parts'] for c in compositions),
                                    'compositions':len(compositions)})
                return [MotifCandidate((x+w/2,y+h/2),(x,y,w,h),.8,c['area'],
                                       c['anchor'],c['issues'])
                        for c in compositions if cell_filter is None or c['cell'] in cell_filter
                        for x,y,w,h in [c['box']]]
        results: list[MotifCandidate] = []
        zones = {(z.column,z.row):z for z in plan_zones(image_bgr,panel_grid)} if settings.adaptive_planning else {}
        plan_log={'stage':'zones','image_size_px':[image_width,image_height],
                  'zones':[asdict(z) for z in zones.values()]}
        if zones:self._plans.append(plan_log)
        base_sensitivity = int(np.clip(settings.sensitivity, 0, 100))
        sensitivities = tuple(
            dict.fromkeys(
                int(np.clip(base_sensitivity + offset, 0, 100))
                for offset in (0, 10, -10, 20, -20)
            )
        )

        for _column, _row, (cell_x, cell_y, cell_width, cell_height) in panel_grid.cells():
            self._progress(f'Checking panel {_row+1}, {_column+1}')
            if cell_filter is not None and (_column,_row) not in cell_filter:
                continue
            left = min(max(cell_x, 0), image_width - 1)
            top = min(max(cell_y, 0), image_height - 1)
            right = min(max(cell_x + cell_width, left + 1), image_width)
            bottom = min(max(cell_y + cell_height, top + 1), image_height)
            # Guides define ownership, not an irreversible foreground crop.
            # Keep surrounding pixels available when ink approaches a seam.
            context = POLICY.context_fraction if settings.adaptive_planning else .10
            padding_x = max(3, int(round((right-left)*context)))
            padding_y = max(3, int(round((bottom-top)*context)))
            crop_left, crop_top = max(0, left-padding_x), max(0, top-padding_y)
            crop_right, crop_bottom = min(image_width, right+padding_x), min(image_height, bottom+padding_y)
            crop = image_bgr[crop_top:crop_bottom, crop_left:crop_right]
            if crop.shape[0] < 8 or crop.shape[1] < 8:
                continue

            zone=zones.get((_column,_row))
            if zone is not None and (zone.strategy == 'local_palette' or background_model is not None):
                analysed=segment_zone(crop,settings.minimum_area_px,
                    (left-crop_left,top-crop_top,right-crop_left,bottom-crop_top),
                    shadow_gain=zone.shadow_gain,background_model=background_model,preserve_detached=preserve_detached)
                if analysed is not None:
                    x,y,w,h=analysed['box']
                    cx,cy=x+w/2+crop_left,y+h/2+crop_top
                    if left <= cx < right and top <= cy < bottom:
                        results.append(MotifCandidate((cx,cy),(x+crop_left,y+crop_top,w,h),
                            analysed['score'],analysed['area'],review_reasons=analysed['issues']))
                        continue
            if region_segmentation and not settings.adaptive_planning:
                region = self._local_colour_region(crop, settings.minimum_area_px,
                    core_bounds=(left-crop_left, top-crop_top, right-crop_left, bottom-crop_top))
                if region is not None and (left <= region.center_px[0]+crop_left < right
                                           and top <= region.center_px[1]+crop_top < bottom):
                    x, y, w, h = region.bounding_box_px
                    results.append(MotifCandidate((region.center_px[0]+crop_left, region.center_px[1]+crop_top),
                                                   (x+crop_left,y+crop_top,w,h), region.score, region.area_px,
                                                   review_reasons=region.review_reasons))
                    continue

            options: list[tuple[float, int, MotifCandidate]] = []
            for pass_sensitivity in sensitivities:
                pass_settings = DetectorSettings(
                    sensitivity=pass_sensitivity,
                    minimum_area_px=settings.minimum_area_px,
                    morphological_cleanup=0. if zone is not None and zone.preserve_detail else settings.morphological_cleanup,
                    merge_distance_px_x=settings.merge_distance_px_x,
                    merge_distance_px_y=settings.merge_distance_px_y,
                    layout_mode="free",
                    adaptive_planning=settings.adaptive_planning,
                )
                local_candidates = self._detect_once(crop, pass_settings, local_context=True) if settings.adaptive_planning else self._detect_once(crop, pass_settings)
                for candidate in local_candidates:
                    # Overlapping windows must not claim their neighbour's core.
                    cx, cy = candidate.center_px[0]+crop_left, candidate.center_px[1]+crop_top
                    if not (left <= cx < right and top <= cy < bottom):
                        continue
                    rank = _panel_candidate_rank(
                        candidate, crop.shape[1], crop.shape[0]
                    )
                    if rank is None:
                        continue
                    x, y, width, height = candidate.bounding_box_px
                    translated = MotifCandidate(
                        center_px=(
                            candidate.center_px[0] + crop_left,
                            candidate.center_px[1] + crop_top,
                        ),
                        bounding_box_px=(
                            x + crop_left,
                            y + crop_top,
                            width,
                            height,
                        ),
                        score=candidate.score,
                        area_px=candidate.area_px,
                        review_reasons=candidate.review_reasons,
                    )
                    options.append(
                        (rank, -abs(pass_sensitivity - base_sensitivity), translated)
                    )
            if options:
                results.append(max(options, key=lambda item: (item[0], item[1]))[2])

        return sorted(results, key=lambda item: (item.center_px[1], item.center_px[0]))

    @staticmethod
    def _local_colour_region(image: np.ndarray, minimum_area: int,
                             core_bounds=None) -> MotifCandidate | None:
        """Separate coherent artwork from the cell border; never seed fixed foreground."""
        h, w = image.shape[:2]
        lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB).astype(np.float32)
        if core_bounds is None:
            sample = lab
        else:
            left, top, right, bottom = core_bounds
            # Sample this panel's background, not the neighbouring panels in
            # the expanded window. This changes seeds, never available pixels.
            inset = max(1, round(min(right-left, bottom-top)*.035))
            sample = lab[top+inset:bottom-inset, left+inset:right-inset]
        border = np.concatenate([sample[0], sample[-1], sample[:,0], sample[:,-1]])
        background_colour = np.median(border, axis=0)
        distance = np.linalg.norm(lab-background_colour, axis=2)
        border_distance = np.linalg.norm(border-background_colour, axis=1)
        threshold = max(10., float(np.percentile(border_distance, 65)))
        mask = np.full((h,w), cv2.GC_PR_BGD, np.uint8)
        mask[distance > threshold] = cv2.GC_PR_FGD
        if core_bounds is not None:
            outside = np.ones((h,w), bool)
            outside[top:bottom, left:right] = False
            mask[outside] = cv2.GC_PR_BGD
        # Only border pixels that agree with the sampled background are fixed.
        # Everything else remains revisable, including artwork near an edge.
        rim = np.zeros((h,w), bool)
        rim[[0,-1],:] = True
        rim[:,[0,-1]] = True
        sure_background = rim & (distance <= max(3., float(np.percentile(border_distance, 25))))
        mask[sure_background] = cv2.GC_BGD
        if not np.any(sure_background) or np.count_nonzero(mask == cv2.GC_PR_FGD) < minimum_area:
            return None
        background, foreground = np.zeros((1,65), np.float64), np.zeros((1,65), np.float64)
        cv2.setRNGSeed(0)
        cv2.grabCut(image, mask, None, background, foreground, 4, cv2.GC_INIT_WITH_MASK)
        selected = np.isin(mask, [cv2.GC_FGD, cv2.GC_PR_FGD])
        ys, xs = np.nonzero(selected)
        area = len(xs)
        if area < minimum_area or area > w*h*.60:
            return None
        x, y, right, bottom = int(xs.min()), int(ys.min()), int(xs.max()+1), int(ys.max()+1)
        contrast = float(np.linalg.norm(lab[selected].mean(axis=0)-lab[~selected].mean(axis=0)))
        score = float(.72*np.clip(contrast/80, 0, 1) + .28*min(1,area/max(1,minimum_area*8)))
        issues = (("Foreground reaches the analysis boundary",)
                  if np.any(selected[rim]) else ())
        return MotifCandidate(((x+right)/2,(y+bottom)/2),(x,y,right-x,bottom-y),score,area,
                              review_reasons=issues)

    def _detect_once(
        self, image_bgr: np.ndarray, settings: DetectorSettings, *, local_context: bool = False
    ) -> list[MotifCandidate]:
        sensitivity = int(np.clip(settings.sensitivity, 0, 100))
        cleanup = float(np.clip(settings.morphological_cleanup, 0.0, 1.0))

        if local_context and max(image_bgr.shape[:2]) > POLICY.max_extent_side:
            h,w = image_bgr.shape[:2]
            factor = POLICY.max_extent_side/max(h,w)
            small = cv2.resize(image_bgr,(round(w*factor),round(h*factor)),interpolation=cv2.INTER_AREA)
            sx,sy = small.shape[1]/w,small.shape[0]/h
            local = replace(settings,minimum_area_px=max(1,round(settings.minimum_area_px*sx*sy)),
                merge_distance_px_x=settings.merge_distance_px_x*sx,
                merge_distance_px_y=settings.merge_distance_px_y*sy)
            return [_scale_candidate(c,1/sx,1/sy,w,h)
                    for c in self._detect_once(small,local,local_context=True)]

        cache = getattr(self,'_contrast_cache',None)
        cached = cache.get(id(image_bgr)) if cache is not None else None
        if cached is not None and cached[0] is image_bgr:
            distance,distance_u8 = cached[1:]
        else:
            distance,distance_u8 = self._contrast_fields(image_bgr)
            if cache is not None and image_bgr.shape[0]*image_bgr.shape[1] >= 200000:
                if len(cache) >= 4:
                    del cache[next(iter(cache))]
                cache[id(image_bgr)] = (image_bgr,distance,distance_u8)

        threshold = int(round(np.interp(sensitivity, [0, 100], [60, 6])))
        _, mask = cv2.threshold(distance_u8, threshold, 255, cv2.THRESH_BINARY)

        if cleanup > 0:
            open_size = _odd_size(1.0 + cleanup * 8.0)
            close_size = _odd_size(3.0 + cleanup * 16.0)
            open_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (open_size, open_size))
            close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_size, close_size))
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_kernel)
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_kernel)
        if not local_context:
            mask = self._remove_camera_surround(mask)
        candidates = self._components(mask,distance,max(1,int(settings.minimum_area_px)),
            image_bgr.shape[1]*image_bgr.shape[0],threshold,
            max(0.,float(settings.merge_distance_px_x)),max(0.,float(settings.merge_distance_px_y)),
            center_strength=distance_u8)
        return sorted(candidates,key=lambda item:(item.center_px[1],item.center_px[0]))

    def _contrast_fields(self,image_bgr):

        lab = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
        background_lab = self._estimate_background(lab)

        # Color distance is intentionally generic: the detector asks only whether
        # a region differs from the locally estimated fabric color.  A background
        # image, rather than one color sampled from the border, is important for
        # camera captures: the bed surround may be dark and illumination across
        # the fabric is rarely uniform.
        delta = lab - background_lab
        distance = np.sqrt(
            0.35 * np.square(delta[:, :, 0])
            + np.square(delta[:, :, 1])
            + np.square(delta[:, :, 2])
        )
        # Gaussian background estimation creates a faint inverse halo around a
        # high-contrast motif.  Pixels that still match the typical fabric color
        # are background, even if that local halo is present.  This small gate
        # preserves real shadows (which do not match the global fabric color).
        typical_fabric_lab = self._estimate_typical_fabric(lab)
        global_delta = lab - typical_fabric_lab.reshape(1, 1, 3)
        global_distance = np.sqrt(
            0.35 * np.square(global_delta[:, :, 0])
            + np.square(global_delta[:, :, 1])
            + np.square(global_delta[:, :, 2])
        )
        distance[global_distance < 6.0] = 0.0
        distance_u8 = np.clip(distance, 0, 255).astype(np.uint8)
        distance_u8 = cv2.GaussianBlur(distance_u8, (5, 5), 0)

        # Local illumination correction reduces the measured distance compared
        # with a single global reference, so its useful threshold range is lower.
        return distance,distance_u8

    @staticmethod
    def _validate_image(image_bgr: np.ndarray) -> None:
        if not isinstance(image_bgr, np.ndarray):
            raise TypeError("image_bgr must be a NumPy array")
        if image_bgr.ndim != 3 or image_bgr.shape[2] != 3:
            raise ValueError("image_bgr must have shape (height, width, 3)")
        if image_bgr.size == 0:
            raise ValueError("image_bgr cannot be empty")

    @staticmethod
    def _estimate_background(lab: np.ndarray) -> np.ndarray:
        """Return a smooth local fabric estimate that follows light and shadow."""
        height, width = lab.shape[:2]
        sigma = max(9.0, min(height, width) * 0.075)
        return cv2.GaussianBlur(
            lab,
            (0, 0),
            sigmaX=sigma,
            sigmaY=sigma,
            borderType=cv2.BORDER_REFLECT,
        )

    @staticmethod
    def _estimate_typical_fabric(lab: np.ndarray) -> np.ndarray:
        """Estimate the common fabric color without trusting the camera border."""
        height, width = lab.shape[:2]
        inset_y = int(round(height * 0.08))
        inset_x = int(round(width * 0.08))
        interior = lab[
            inset_y : max(inset_y + 1, height - inset_y),
            inset_x : max(inset_x + 1, width - inset_x),
        ]
        return np.median(interior.reshape(-1, 3), axis=0)

    @staticmethod
    def _remove_camera_surround(mask: np.ndarray) -> np.ndarray:
        """Remove broad foreground regions connected to the camera frame.

        A dark laser bed around lighter fabric is deliberately foreground in the
        color-distance mask.  It must not be allowed to surround and merge every
        motif.  Small clipped motifs are retained; only components spanning a
        substantial part of an image dimension are treated as camera surround.
        """
        height, width = mask.shape
        count, labels, stats, _centroids = cv2.connectedComponentsWithStats(
            mask, connectivity=8
        )
        cleaned = mask.copy()
        for label in range(1, count):
            x, y, component_width, component_height, _area = (
                int(value) for value in stats[label]
            )
            touches_border = (
                x == 0
                or y == 0
                or x + component_width == width
                or y + component_height == height
            )
            spans_frame = (
                component_width >= width * 0.25
                or component_height >= height * 0.25
            )
            if touches_border and spans_frame:
                cleaned[labels == label] = 0
        return cleaned

    @staticmethod
    def _components(
        mask: np.ndarray,
        distance: np.ndarray,
        minimum_area_px: int,
        total_area_px: int,
        threshold: int,
        merge_distance_px_x: float,
        merge_distance_px_y: float,
        center_strength: np.ndarray | None = None,
    ) -> list[MotifCandidate]:
        count, labels, stats, _centroids = cv2.connectedComponentsWithStats(
            mask, connectivity=8
        )
        components: list[_RawComponent] = []
        maximum_area = total_area_px * 0.30
        fragment_floor = max(4, int(round(minimum_area_px * 0.04)))
        contrast_sums = np.bincount(labels.ravel(),weights=distance.ravel(),minlength=count)
        for label in range(1, count):
            x, y, width, height, area = (int(value) for value in stats[label])
            if area < fragment_floor or area > maximum_area:
                continue
            contrast = float(contrast_sums[label]/area)
            components.append(
                _RawComponent(
                    (x, y, width, height),
                    area,
                    contrast,
                    label,
                )
            )

        groups = _group_nearby_components(
            components,
            merge_distance_px_x,
            merge_distance_px_y,
            core_area_px=max(fragment_floor, int(round(minimum_area_px * 0.5))),
        )
        groups = _attach_orphan_groups(
            groups,
            minimum_area_px,
            merge_distance_px_x,
            merge_distance_px_y,
        )
        result: list[MotifCandidate] = []
        for group in groups:
            area = sum(item.area_px for item in group)
            if area < minimum_area_px or area > maximum_area:
                continue
            x = min(item.bounding_box_px[0] for item in group)
            y = min(item.bounding_box_px[1] for item in group)
            right = max(
                item.bounding_box_px[0] + item.bounding_box_px[2] for item in group
            )
            bottom = max(
                item.bounding_box_px[1] + item.bounding_box_px[3] for item in group
            )
            # Detection remains permissive so pale or separated artwork is not
            # lost.  Centering uses a stronger subset and trimmed extents so one
            # speck, fabric mark, or weak merged fragment cannot pull the cut away
            # from the motif's visual core.  Unlike an ink centroid, the midpoint
            # of the robust extents does not favor visually dense lower sections.
            center = MotifDetector._robust_group_center(
                labels,
                group,
                (x, y, right, bottom),
                center_strength,
                threshold,
            )
            contrast = sum(item.contrast * item.area_px for item in group) / area
            contrast_score = np.clip((contrast - threshold) / 80.0, 0.0, 1.0)
            area_score = np.clip(area / max(minimum_area_px * 8.0, 1.0), 0.0, 1.0)
            score = float(0.72 * contrast_score + 0.28 * area_score)
            result.append(
                MotifCandidate(center, (x, y, right - x, bottom - y), score, area)
            )
        return result

    @staticmethod
    def _robust_group_center(
        labels: np.ndarray,
        group: list[_RawComponent],
        extent: tuple[int, int, int, int],
        center_strength: np.ndarray | None,
        threshold: int,
    ) -> tuple[float, float]:
        """Center a group on high-confidence pixels after trimming weak extremes."""
        x, y, right, bottom = extent
        fallback = ((x + right) / 2.0, (y + bottom) / 2.0)
        label_ids = [
            component.label_id for component in group if component.label_id > 0
        ]
        if center_strength is None or not label_ids:
            return fallback

        group_mask = np.isin(labels[y:bottom, x:right], label_ids)
        strength = center_strength[y:bottom, x:right]
        strong_mask = group_mask & (strength >= min(255, threshold + 6))
        minimum_strong_area = max(
            20,
            int(round(sum(component.area_px for component in group) * 0.10)),
        )
        center_mask = (
            strong_mask
            if int(np.count_nonzero(strong_mask)) >= minimum_strong_area
            else group_mask
        )
        rows, columns = np.nonzero(center_mask)
        if columns.size == 0:
            return fallback

        left = float(np.quantile(columns, 0.10))
        robust_right = float(np.quantile(columns, 0.90))
        top = float(np.quantile(rows, 0.10))
        robust_bottom = float(np.quantile(rows, 0.90))
        return (
            x + (left + robust_right) / 2.0,
            y + (top + robust_bottom) / 2.0,
        )


def _odd_size(value: float) -> int:
    rounded = max(1, int(round(value)))
    return rounded if rounded % 2 == 1 else rounded + 1


def infer_panel_grid(
    image_bgr: np.ndarray,
    candidates: list[MotifCandidate] | None = None,
) -> PanelGrid | None:
    """Infer repeated panel boundaries from seams and broad fabric changes.

    Candidate centres only validate a visual grid proposal; they never create the
    proposal. This keeps the panel structure independent from motif detection.
    """

    printed = infer_printed_panel_grid(image_bgr)
    if printed is not None:
        return printed
    height, width = image_bgr.shape[:2]
    if width < 80 or height < 80:
        return None
    lab = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    softened = cv2.GaussianBlur(lab, (5, 5), 0)
    vertical_difference = np.linalg.norm(
        softened[:, 1:, :] - softened[:, :-1, :], axis=2
    )
    horizontal_difference = np.linalg.norm(
        softened[1:, :, :] - softened[:-1, :, :], axis=2
    )
    vertical_profile = np.percentile(vertical_difference, 72, axis=0)
    horizontal_profile = np.percentile(horizontal_difference, 72, axis=1)
    vertical_profile = cv2.GaussianBlur(
        vertical_profile.reshape(1, -1), (0, 0), sigmaX=2.0
    ).reshape(-1)
    horizontal_profile = cv2.GaussianBlur(
        horizontal_profile.reshape(-1, 1), (0, 0), sigmaX=0.0, sigmaY=2.0
    ).reshape(-1)

    x_fits = {
        count: _fit_regular_boundaries(vertical_profile, width, count)
        for count in range(2, 13)
    }
    y_fits = {
        count: _fit_regular_boundaries(horizontal_profile, height, count)
        for count in range(2, 11)
    }
    choices: list[tuple[float, float, int, int, tuple[float, ...], tuple[float, ...]]] = []
    candidate_count = len(candidates or [])
    candidate_grid = (
        _infer_regular_tile_grid(candidates, width, height) if candidates else None
    )
    for columns, x_fit in x_fits.items():
        if x_fit is None:
            continue
        x_score, x_lines = x_fit
        for rows, y_fit in y_fits.items():
            if y_fit is None:
                continue
            y_score, y_lines = y_fit
            tile_aspect = (width / columns) / (height / rows)
            if not 0.65 <= tile_aspect <= 1.50:
                continue
            layout_score = 0.52 * x_score + 0.48 * y_score
            occupancy = 0.0
            duplicates = 0.0
            if candidates:
                occupied = _candidate_cells_for_lines(candidates, x_lines, y_lines)
                expected = columns * rows
                occupancy = len(occupied) / expected
                duplicates = max(0, candidate_count - len(occupied)) / candidate_count
                layout_score += 0.35 * occupancy - 0.40 * duplicates
                layout_score -= 1.20 * abs(candidate_count - expected) / max(
                    candidate_count, expected
                )
                if candidate_grid == (columns, rows):
                    layout_score += 0.75
                elif candidate_grid is not None:
                    layout_score -= 0.08 * (
                        abs(candidate_grid[0] - columns)
                        + abs(candidate_grid[1] - rows)
                    )
            layout_score -= 0.035 * abs(float(np.log(tile_aspect)))
            # Reward grids supported along both axes rather than one excellent
            # projection hiding a weak or absent perpendicular structure.
            support = min(x_score, y_score)
            choices.append(
                (
                    layout_score,
                    support,
                    columns,
                    rows,
                    x_lines,
                    y_lines,
                )
            )
    if not choices:
        return None
    choices.sort(reverse=True)
    best_score, support, columns, rows, x_lines, y_lines = choices[0]
    runner_up = choices[1][0] if len(choices) > 1 else 0.0
    candidate_supported = candidate_grid == (columns, rows)
    if (support < 0.22 and not candidate_supported) or best_score < 0.34:
        return None
    regular_deviation = _grid_regular_deviation(x_lines, width, y_lines, height)
    if regular_deviation > 0.055:
        return None
    # A uniform image can contain motifs arranged in rows without being a
    # patchwork. Require broad fabric change on at least one axis before a
    # centre-supported proposal switches the detector into panel mode.
    if candidate_supported:
        broad_contrast = _broad_grid_contrast(lab, x_lines, y_lines)
        if broad_contrast < 4.0:
            return None
    separation = max(0.0, best_score - runner_up)
    confidence = float(
        np.clip(
            0.42
            + support * 0.35
            + separation * 1.8
            + (0.24 if candidate_supported else 0.0),
            0.0,
            0.98,
        )
    )
    return PanelGrid(
        x_lines_px=x_lines,
        y_lines_px=y_lines,
        confidence=confidence,
        source="automatic",
    )


def _broad_grid_contrast(
    lab: np.ndarray,
    x_lines: tuple[float, ...],
    y_lines: tuple[float, ...],
) -> float:
    height, width = lab.shape[:2]
    sample = max(2, int(round(min(width, height) * 0.006)))
    values: list[float] = []
    for position in x_lines[1:-1]:
        x = int(round(position))
        if x - sample - 1 < 0 or x + sample + 1 > width:
            continue
        left = np.median(lab[:, x - sample - 1 : x - 1, :], axis=1)
        right = np.median(lab[:, x + 1 : x + sample + 1, :], axis=1)
        values.append(float(np.median(np.linalg.norm(left - right, axis=1))))
    for position in y_lines[1:-1]:
        y = int(round(position))
        if y - sample - 1 < 0 or y + sample + 1 > height:
            continue
        top = np.median(lab[y - sample - 1 : y - 1, :, :], axis=0)
        bottom = np.median(lab[y + 1 : y + sample + 1, :, :], axis=0)
        values.append(float(np.median(np.linalg.norm(top - bottom, axis=1))))
    return max(values, default=0.0)


def _grid_regular_deviation(
    x_lines: tuple[float, ...],
    width: int,
    y_lines: tuple[float, ...],
    height: int,
) -> float:
    deviations: list[float] = []
    for index, position in enumerate(x_lines[1:-1], 1):
        step = width / (len(x_lines) - 1)
        deviations.append(abs(position - index * step) / max(step, 1.0))
    for index, position in enumerate(y_lines[1:-1], 1):
        step = height / (len(y_lines) - 1)
        deviations.append(abs(position - index * step) / max(step, 1.0))
    return float(np.mean(deviations)) if deviations else 0.0


def _fit_regular_boundaries(
    profile: np.ndarray, image_length: int, count: int
) -> tuple[float, tuple[float, ...]] | None:
    if profile.size < 4 or count < 2:
        return None
    baseline = float(np.median(profile))
    high = float(np.percentile(profile, 96))
    scale = high - baseline
    if scale <= 1e-6:
        return None
    step = image_length / count
    radius = max(2, int(round(step * 0.13)))
    selected: list[float] = []
    strengths: list[float] = []
    regularity: list[float] = []
    for index in range(1, count):
        expected = index * step
        center = int(round(expected)) - 1
        start = max(0, center - radius)
        stop = min(profile.size, center + radius + 1)
        if stop <= start:
            return None
        local = profile[start:stop]
        offsets = np.arange(start, stop, dtype=np.float32) + 1.0
        normalized = np.clip((local - baseline) / scale, 0.0, 1.5)
        displacement = np.abs(offsets - expected) / max(radius, 1)
        objective = normalized - 0.20 * displacement
        chosen_offset = int(np.argmax(objective))
        position = float(offsets[chosen_offset])
        selected.append(position)
        strengths.append(float(normalized[chosen_offset]))
        regularity.append(float(displacement[chosen_offset]))
    if not strengths:
        return None
    lower_quartile = float(np.quantile(strengths, 0.25))
    score = (
        0.58 * float(np.mean(strengths))
        + 0.32 * lower_quartile
        - 0.10 * float(np.mean(regularity))
    )
    return score, (0.0, *selected, float(image_length))


def _candidate_cells_for_lines(
    candidates: list[MotifCandidate],
    x_lines: tuple[float, ...],
    y_lines: tuple[float, ...],
) -> set[tuple[int, int]]:
    occupied: set[tuple[int, int]] = set()
    for candidate in candidates:
        column = int(np.searchsorted(x_lines, candidate.center_px[0], side="right") - 1)
        row = int(np.searchsorted(y_lines, candidate.center_px[1], side="right") - 1)
        column = min(max(column, 0), len(x_lines) - 2)
        row = min(max(row, 0), len(y_lines) - 2)
        occupied.add((column, row))
    return occupied


def _panel_candidate_rank(
    candidate: MotifCandidate, panel_width: int, panel_height: int
) -> float | None:
    x, y, width, height = candidate.bounding_box_px
    if width <= 0 or height <= 0:
        return None
    width_ratio = width / panel_width
    height_ratio = height / panel_height
    if (width_ratio > 0.86 and height_ratio < 0.10) or (
        height_ratio > 0.86 and width_ratio < 0.10
    ):
        return None
    center_x = candidate.center_px[0] / panel_width
    center_y = candidate.center_px[1] / panel_height
    center_distance = float(np.hypot(center_x - 0.5, center_y - 0.5)) / 0.7072
    centrality = np.clip(1.0 - center_distance, 0.0, 1.0)
    area_ratio = candidate.area_px / max(1, panel_width * panel_height)
    useful_area = np.clip(area_ratio / 0.08, 0.0, 1.0)
    oversized_penalty = np.clip((area_ratio - 0.48) / 0.32, 0.0, 1.0)
    edge_penalty = 0.0
    if x <= 1 or y <= 1 or x + width >= panel_width - 1 or y + height >= panel_height - 1:
        edge_penalty = 0.14
    return float(
        0.44 * candidate.score
        + 0.38 * centrality
        + 0.18 * useful_area
        - 0.26 * oversized_penalty
        - edge_penalty
    )


def _infer_regular_tile_grid(
    candidates: list[MotifCandidate],
    image_width: int,
    image_height: int,
) -> tuple[int, int] | None:
    """Infer an approximately square repeated-panel layout from candidate centers.

    The inference is deliberately conservative. It requires most panels to be
    occupied, centers to sit near regularly spaced panel centers, and the best
    row/column hypothesis to beat alternatives. Free-form layouts therefore keep
    the normal single-threshold behavior.
    """
    count = len(candidates)
    if count < 8 or image_width <= 0 or image_height <= 0:
        return None

    choices: list[tuple[float, int, int, float, float]] = []
    for rows in range(2, 11):
        for columns in range(2, 13):
            expected_count = rows * columns
            if expected_count < count * 0.82 or expected_count > count * 1.22:
                continue
            tile_aspect = (image_width / columns) / (image_height / rows)
            if not 0.72 <= tile_aspect <= 1.38:
                continue
            cells = _candidates_by_tile(
                candidates, columns, rows, image_width, image_height
            )
            offsets: list[float] = []
            for candidate in candidates:
                normalized_x = candidate.center_px[0] * columns / image_width
                normalized_y = candidate.center_px[1] * rows / image_height
                cell_x = min(columns - 1, max(0, int(normalized_x)))
                cell_y = min(rows - 1, max(0, int(normalized_y)))
                offsets.append(
                    abs(normalized_x - cell_x - 0.5)
                    + abs(normalized_y - cell_y - 0.5)
                )
            occupancy = len(cells) / expected_count
            duplicates = (count - len(cells)) / count
            alignment = float(np.median(offsets))
            score = (
                occupancy
                - 0.45 * duplicates
                - 0.28 * alignment
                - 0.10 * abs(float(np.log(tile_aspect)))
            )
            choices.append((score, columns, rows, occupancy, alignment))

    if not choices:
        return None
    choices.sort(reverse=True)
    best_score, columns, rows, occupancy, alignment = choices[0]
    runner_up_score = choices[1][0] if len(choices) > 1 else float("-inf")
    if (
        best_score < 0.82
        or occupancy < 0.82
        or alignment > 0.26
        or best_score - runner_up_score < 0.01
    ):
        return None
    return columns, rows


def _candidates_by_tile(
    candidates: list[MotifCandidate],
    columns: int,
    rows: int,
    image_width: int,
    image_height: int,
) -> dict[tuple[int, int], list[MotifCandidate]]:
    grouped: dict[tuple[int, int], list[MotifCandidate]] = {}
    for candidate in candidates:
        column = min(
            columns - 1,
            max(0, int(candidate.center_px[0] * columns / image_width)),
        )
        row = min(
            rows - 1,
            max(0, int(candidate.center_px[1] * rows / image_height)),
        )
        grouped.setdefault((column, row), []).append(candidate)
    return grouped


def _consolidate_tile_candidates(
    candidates: list[MotifCandidate],
    tile_width: float | None = None,
    tile_height: float | None = None,
) -> MotifCandidate:
    """Return one artwork extent without absorbing thin panel seams or marks."""
    if len(candidates) == 1:
        return candidates[0]
    ordered = sorted(candidates, key=lambda item: item.area_px, reverse=True)
    main = ordered[0]
    retained = [main]
    for candidate in ordered[1:]:
        if tile_width is None or tile_height is None:
            retained.append(candidate)
            continue
        _x, _y, width, height = candidate.bounding_box_px
        area_ratio = candidate.area_px / max(1, main.area_px)
        minimum_dimension_ratio = min(width / tile_width, height / tile_height)
        gap_x, gap_y = _bounding_box_gap(
            main.bounding_box_px, candidate.bounding_box_px
        )
        close_to_main = gap_x <= tile_width * 0.10 and gap_y <= tile_height * 0.10
        # Legitimate detached details have useful area or two-dimensional shape.
        # A long one-pixel-wide seam has neither and must never enlarge artwork.
        substantial = area_ratio >= 0.12 or minimum_dimension_ratio >= 0.08
        if close_to_main and substantial:
            retained.append(candidate)

    left = min(candidate.bounding_box_px[0] for candidate in retained)
    top = min(candidate.bounding_box_px[1] for candidate in retained)
    right = max(
        candidate.bounding_box_px[0] + candidate.bounding_box_px[2]
        for candidate in retained
    )
    bottom = max(
        candidate.bounding_box_px[1] + candidate.bounding_box_px[3]
        for candidate in retained
    )
    return MotifCandidate(
        center_px=main.center_px,
        bounding_box_px=(left, top, right - left, bottom - top),
        score=main.score,
        area_px=sum(candidate.area_px for candidate in retained),
    )


def _group_nearby_components(
    components: list[_RawComponent],
    merge_distance_px_x: float,
    merge_distance_px_y: float,
    core_area_px: int = 1,
) -> list[list[_RawComponent]]:
    """Group nearby components without letting texture specks bridge motifs.

    Substantial components may form a group directly. Small fragments are then
    assigned to their nearest substantial component, but never act as links
    between two groups. This prevents a chain of dots or printed background marks
    from merging adjacent motifs across several quilt cells.
    """
    if not components:
        return []
    parents = list(range(len(components)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(first: int, second: int) -> None:
        root_first, root_second = find(first), find(second)
        if root_first != root_second:
            parents[root_second] = root_first

    core_indices = [
        index
        for index, component in enumerate(components)
        if component.area_px >= core_area_px
    ]
    core_index_set = set(core_indices)
    fragment_indices = [
        index for index in range(len(components)) if index not in core_index_set
    ]

    for offset, first in enumerate(core_indices):
        for second in core_indices[offset + 1 :]:
            if _components_are_near(
                components[first],
                components[second],
                merge_distance_px_x,
                merge_distance_px_y,
            ):
                union(first, second)

    grouped: dict[int, list[_RawComponent]] = {}
    for index in core_indices:
        grouped.setdefault(find(index), []).append(components[index])

    unassigned_fragments: list[int] = []
    for fragment_index in fragment_indices:
        nearest: tuple[float, int] | None = None
        for core_index in core_indices:
            distance = _normalized_component_distance(
                components[fragment_index],
                components[core_index],
                merge_distance_px_x,
                merge_distance_px_y,
            )
            if distance <= 1.0 and (nearest is None or distance < nearest[0]):
                nearest = distance, core_index
        if nearest is None:
            unassigned_fragments.append(fragment_index)
        else:
            grouped.setdefault(find(nearest[1]), []).append(
                components[fragment_index]
            )

    # Preserve motifs made exclusively from small nearby pieces, while keeping
    # them isolated from the already-established core groups.
    for offset, first in enumerate(unassigned_fragments):
        for second in unassigned_fragments[offset + 1 :]:
            if _components_are_near(
                components[first],
                components[second],
                merge_distance_px_x,
                merge_distance_px_y,
            ):
                union(first, second)
    for index in unassigned_fragments:
        grouped.setdefault(find(index), []).append(components[index])
    return list(grouped.values())


def _components_are_near(
    first: _RawComponent,
    second: _RawComponent,
    merge_distance_px_x: float,
    merge_distance_px_y: float,
) -> bool:
    return (
        _normalized_component_distance(
            first,
            second,
            merge_distance_px_x,
            merge_distance_px_y,
        )
        <= 1.0
    )


def _attach_orphan_groups(
    groups: list[list[_RawComponent]],
    minimum_area_px: int,
    merge_distance_px_x: float,
    merge_distance_px_y: float,
) -> list[list[_RawComponent]]:
    """Attach one small detached detail to its single obvious parent motif.

    A cherry, antenna, or flag can sit slightly beyond the normal merge radius.
    Only groups under three minimum areas qualify, and their parent must be at
    least three times larger. Choosing exactly one nearest parent avoids restoring
    the texture-bridge problem prevented by the core/fragment grouping pass.
    """
    if len(groups) < 2:
        return groups

    merged = [list(group) for group in groups]
    removed: set[int] = set()
    maximum_orphan_area = minimum_area_px * 3
    for orphan_index, orphan in enumerate(merged):
        if orphan_index in removed:
            continue
        orphan_area = sum(component.area_px for component in orphan)
        if orphan_area > maximum_orphan_area:
            continue
        orphan_box = _group_bounding_box(orphan)
        synthetic_orphan = _RawComponent(orphan_box, orphan_area, 0.0)
        candidates: list[tuple[float, int]] = []
        for parent_index, parent in enumerate(merged):
            if parent_index == orphan_index or parent_index in removed:
                continue
            parent_area = sum(component.area_px for component in parent)
            if parent_area < orphan_area * 3:
                continue
            synthetic_parent = _RawComponent(
                _group_bounding_box(parent), parent_area, 0.0
            )
            distance = _normalized_component_distance(
                synthetic_orphan,
                synthetic_parent,
                merge_distance_px_x * 2.0,
                merge_distance_px_y * 2.0,
            )
            if distance <= 1.0:
                candidates.append((distance, parent_index))
        if not candidates:
            continue
        candidates.sort()
        # An orphan midway between two similarly near motifs is ambiguous and
        # must remain independent for manual review.
        if len(candidates) > 1 and candidates[1][0] <= candidates[0][0] * 1.25 + 0.05:
            continue
        parent_index = candidates[0][1]
        merged[parent_index].extend(orphan)
        removed.add(orphan_index)
    return [group for index, group in enumerate(merged) if index not in removed]


def _group_bounding_box(
    group: list[_RawComponent],
) -> tuple[int, int, int, int]:
    left = min(component.bounding_box_px[0] for component in group)
    top = min(component.bounding_box_px[1] for component in group)
    right = max(
        component.bounding_box_px[0] + component.bounding_box_px[2]
        for component in group
    )
    bottom = max(
        component.bounding_box_px[1] + component.bounding_box_px[3]
        for component in group
    )
    return left, top, right - left, bottom - top


def _normalized_component_distance(
    first: _RawComponent,
    second: _RawComponent,
    merge_distance_px_x: float,
    merge_distance_px_y: float,
) -> float:
    gap_x, gap_y = _bounding_box_gap(
        first.bounding_box_px, second.bounding_box_px
    )
    if gap_x == 0.0 and gap_y == 0.0:
        return 0.0
    if merge_distance_px_x <= 0.0 or merge_distance_px_y <= 0.0:
        return float("inf")
    return (
        (gap_x / merge_distance_px_x) ** 2
        + (gap_y / merge_distance_px_y) ** 2
    )


def _bounding_box_gap(
    first: tuple[int, int, int, int], second: tuple[int, int, int, int]
) -> tuple[float, float]:
    first_x, first_y, first_width, first_height = first
    second_x, second_y, second_width, second_height = second
    gap_x = max(
        first_x - (second_x + second_width),
        second_x - (first_x + first_width),
        0,
    )
    gap_y = max(
        first_y - (second_y + second_height),
        second_y - (first_y + first_height),
        0,
    )
    return float(gap_x), float(gap_y)
