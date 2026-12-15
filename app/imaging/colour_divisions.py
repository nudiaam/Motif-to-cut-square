"""Optional panel fit for adjacent patterned backgrounds with shared colour edges."""
from dataclasses import dataclass, replace
from itertools import combinations

import cv2 as cv
import numpy as np

from .detector import DetectionResult, MotifDetector
from .panel_grid import PanelGrid


def _edges(pic):
    lab = cv.cvtColor(pic, cv.COLOR_BGR2LAB).astype("float32")
    lab[:, :, 0] *= .65
    lab = cv.GaussianBlur(lab, (5, 5), .85)
    gradients = [np.linalg.norm(cv.Sobel(lab, -1, dx, 1-dx), axis=2) / 8 for dx in (1, 0)]
    horizontal, vertical = gradients
    for a, b in ((horizontal, vertical), (vertical, horizontal)):
        # Suppress diagonal texture and limit the influence of strong local edges.
        v = np.maximum(a - 1.6*b, 0)
        yield np.minimum(v / (cv.blur(v, (25, 25)) + 1.5), 5)


def _profile(edges, axis, angle):
    """Integrate parallel scan lines, trimming strips dominated by artwork."""
    v = edges.T if axis else edges
    h, w = v.shape
    slope = np.tan(np.deg2rad(angle)) * (-1 if axis else 1)
    margin = round(h * .08)
    rows = np.arange(margin, h-margin, 3, dtype=np.float32)
    xx = np.arange(w, dtype=np.float32) + np.float32(slope) * (rows[:, None] - (h-1)*.5)
    z = cv.remap(v, xx, np.broadcast_to(rows[:, None], xx.shape), cv.INTER_LINEAR)
    strips = z[:len(z)//12*12].reshape(12, -1, w).mean(axis=1)
    p = np.sort(strips, axis=0)[1:-3].mean(axis=0)
    return cv.GaussianBlur(p[None, :], (7, 1), .85).ravel()


def _peaks(p, limit, margin, spacing, minimum=0):
    picked = []
    for i in np.argsort(-p):
        if p[i] < minimum or len(picked) >= limit:
            break
        if (margin*len(p) < i < (1-margin)*len(p)
                and all(abs(i-j) > len(p)*spacing for j in picked)):
            picked.append(int(i))
    return picked


def _orientation(edges, axis):
    def score(angle):
        p = _profile(edges, axis, angle)
        # Ignore the strongest edge, which may be the fabric perimeter.
        return p[_peaks(p, 6, .025, .045)[1:]].sum()
    return max(np.arange(-3, 3.01, .125), key=score)


def _band_scores(pic, axis):
    lab = cv.cvtColor(pic, cv.COLOR_BGR2LAB).astype("float32")
    lab[:, :, 0] *= .5
    if axis:
        lab = lab.transpose(1, 0, 2)
    scores = []
    rim = round(len(lab) * .07)
    for gap in (3, 5, 7):
        smooth = cv.blur(lab, (gap*2-1, 9))
        diff = np.linalg.norm(smooth[:, 2*gap:] - smooth[:, :-2*gap], axis=2).clip(0, 50)
        norm = diff / (cv.blur(diff, (35, 5)) + 4)
        scores.append(np.pad(norm[rim:-rim].mean(axis=0), gap))
    return np.mean(scores, axis=0)


@dataclass(frozen=True)
class _Fit:
    lines: tuple[float, ...]
    pitch: float
    score: float


def _series(p):
    """Every division must have its own observed peak, including both ends."""
    floor = np.median(p)
    high = floor + max(.08, .75*np.median(abs(p-floor)))
    peaks = np.array(sorted(_peaks(p, 32, .01, .018, high)))
    results = {}
    for left, right in combinations(peaks, 2):
        span = right - left
        if span < .72*len(p):
            continue
        for n in range(3, min(14, len(peaks))):
            pitch = span / n
            if pitch < .07*len(p):
                break
            indices = np.arange(n+1)
            pred = left + pitch*indices
            picked = peaks[np.argmin(abs(pred[:, None] - peaks), axis=1)]
            err = abs(pred-picked) / pitch
            if (err.max() > .052 or np.median(p[picked]) < floor+.35
                    or np.mean(p[picked] > floor+.3) < .60):
                continue
            coef = np.polyfit(indices, picked, 1)
            score = (np.sqrt(len(picked)) * np.mean(np.minimum(p[picked]-floor, .7))
                     * (span/len(p)) * (1-err.mean()*4))
            results[tuple(picked)] = _Fit(tuple(np.polyval(coef, indices)), coef[0], score)
    return results.values()


def _fit_axes(pic, progress):
    edges = list(_edges(pic))
    angles = [_orientation(v, axis) for axis, v in enumerate(edges)]
    if abs(angles[0]-angles[1]) > .55:
        return None
    progress("Checking repeated colour divisions")
    h, w = pic.shape[:2]
    angle = float(np.mean(angles))
    matrix = cv.getRotationMatrix2D(((w-1)/2, (h-1)/2), -angle, 1)
    view = cv.warpAffine(pic, matrix, (w, h), borderMode=cv.BORDER_REFLECT)
    xs, ys = [_series(_band_scores(view, i) + .28*_profile(v, i, angle))
              for i, v in enumerate(edges)]
    pairs = [(x.score+y.score, x, y) for x in xs for y in ys if abs(x.pitch/y.pitch-1) < .08]
    pairs.sort(key=lambda t: -t[0])
    if not pairs or (len(pairs) > 1 and pairs[1][0] > .96*pairs[0][0]):
        return None
    _, x, y = pairs[0]
    for fit, size in ((x, w), (y, h)):
        if max(fit.lines[0], size-1-fit.lines[-1]) >= fit.pitch*.95:
            return None  # Another row or column might have been omitted.
    return view, cv.invertAffineTransform(matrix), x.lines, y.lines


def _project_candidate(candidate, matrix, width, height):
    def point(p):
        return tuple((matrix @ (*p, 1.)).tolist()) if p is not None else None

    def box(bounds):
        x, y, w, h = bounds
        corners = np.array([point((i, j)) for i in (x, x+w) for j in (y, y+h)])
        left, top = np.maximum(0, np.floor(corners.min(axis=0))).astype(int).tolist()
        right, bottom = np.minimum((width, height), np.ceil(corners.max(axis=0))).astype(int).tolist()
        return left, top, max(1, right-left), max(1, bottom-top)

    return replace(candidate, center_px=point(candidate.center_px),
                   layout_center_px=point(candidate.layout_center_px),
                   bounding_box_px=box(candidate.bounding_box_px),
                   area_px=max(1, round(candidate.area_px*abs(np.linalg.det(matrix[:, :2])))),
                   artwork_support_boxes_px=tuple(map(box, candidate.artwork_support_boxes_px)))


def detect_colour_divisions(image, settings, progress):
    """Measure on a bounded copy. Return every public point in source pixels."""
    height, width = image.shape[:2]
    scale = min(1., 1064/max(height, width))
    w, h = round(width*scale), round(height*scale)
    if min(w, h) < 128:
        return None
    pic = cv.resize(image, (w, h), interpolation=cv.INTER_AREA) if scale < 1 else image
    fit = _fit_axes(pic, progress)
    if fit is None:
        return None
    view, matrix, xs, ys = fit
    guides = PanelGrid(xs, ys, 1., "manual")
    local = replace(settings, minimum_area_px=max(1, round(settings.minimum_area_px*w*h/(width*height))),
                    merge_distance_px_x=settings.merge_distance_px_x*w/width,
                    merge_distance_px_y=settings.merge_distance_px_y*h/height)
    detector = MotifDetector()
    detector.parallel_outlines = True
    detector.progress_callback = progress
    result = detector.detect_with_guides(view, local, guides)
    hits = set()
    for c in result.candidates:
        x, y, bw, bh = c.bounding_box_px
        col = np.searchsorted(xs, x+bw/2)-1
        row = np.searchsorted(ys, y+bh/2)-1
        if not (0 <= col < guides.columns and 0 <= row < guides.rows) or (col, row) in hits:
            return None
        hits.add((col, row))
    if len(hits) != guides.columns*guides.rows:
        return None
    matrix *= np.array([[width/w], [height/h]])
    vertices = cv.transform(np.stack(np.meshgrid(xs, ys), axis=-1), matrix)
    regions = np.stack((vertices[:-1, :-1], vertices[:-1, 1:], vertices[1:, 1:],
                        vertices[1:, :-1]), axis=2).reshape(-1, 4, 2)
    centers = regions.mean(axis=1)
    grid = PanelGrid(tuple(vertices[:, :, 0].mean(axis=0)), tuple(vertices[:, :, 1].mean(axis=1)),
                     .90, "verified_print",
                     lattice=(tuple(centers[0]), tuple(centers[1]-centers[0]),
                              tuple(centers[guides.columns]-centers[0])),
                     cell_regions_px=tuple(tuple(map(tuple, poly)) for poly in regions.tolist()),
                     cell_centers_px=tuple(map(tuple, centers.tolist())),
                     review_reasons=("Check the printed divisions and outside edges.",))
    return DetectionResult(tuple(_project_candidate(c, matrix, width, height)
                                 for c in result.candidates), grid)
