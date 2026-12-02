"""Verify a proposed panel using sparse cross-sections of the original print."""
import cv2
import numpy as np

from .panel_grid import PanelGrid


def _profiles(image, transverse, pitch, colour_step):
    """Two independent strips per cell. Cost depends on strip area, not bed area."""
    span = np.median(np.diff(transverse))
    radius = max(3, min(56, round(span * (.15 if colour_step else .075))))
    gap = max(2, min(8, round(pitch * .017)))
    positions, profiles = [], []
    for lo, hi in zip(transverse, transverse[1:]):
        for fraction in (.28, .72):
            x = round(lo + fraction * (hi - lo))
            if x < radius or x + radius >= image.shape[1]:
                continue
            strip = image[:, x-radius:x+radius+1]
            profile = cv2.reduce(np.ascontiguousarray(strip), 1, cv2.REDUCE_AVG,
                                 dtype=cv2.CV_32F)[:, 0]
            before, after = profile[:-2*gap], profile[2*gap:]
            if colour_step:
                chromaticity = profile / np.maximum(24.,profile.mean(axis=1,keepdims=True)) * 160.
                smooth = cv2.blur(profile if colour_step=='intensity' else chromaticity, (1, gap | 1))
                signal = np.linalg.norm(smooth[2*gap:] - smooth[:-2*gap], axis=1)
            else:
                middle = profile[gap:-gap]
                signal = np.minimum(middle-before, middle-after).mean(axis=1)
            profiles.append(np.pad(signal, gap))
            positions.append(x)
    return np.asarray(positions), np.asarray(profiles)


def _trace(positions, profiles, seed, radius, pitch):
    """Fit a gently inclined division by consensus across separated strips."""
    low = max(1, round(seed-radius))
    high = min(profiles.shape[1]-1, round(seed+radius)+1)
    if high-low < 5 or len(positions) < 4:
        return None
    band = profiles[:, low:high]
    local = cv2.dilate(band, np.ones((1, max(5, round(pitch*.05)|1)), np.uint8))
    baseline = np.median(band, axis=1, keepdims=True)
    noise = np.median(abs(band-baseline), axis=1, keepdims=True)
    peaks = (band == local) & (band > baseline + np.maximum(4., 3*noise))
    strengths = np.where(peaks, band-baseline, 0.)
    count = min(6, high-low)
    indices = np.argsort(strengths, axis=1)[:, -count:]
    values = np.where(np.take_along_axis(strengths, indices, axis=1)>0, indices+low, -1.e5)
    # Pair a peak on each side of the panel and count the independent witnesses.
    left, right = np.where(positions < np.quantile(positions,.4))[0], np.where(positions > np.quantile(positions,.6))[0]
    a,b = np.meshgrid(left,right,indexing='ij')
    a,b = a.ravel(), b.ravel()
    slopes = (values[b,None,:]-values[a,:,None]) / (positions[b]-positions[a])[:,None,None]
    intercepts = values[a,:,None] - slopes*positions[a,None,None]
    keep = (abs(slopes)<.11) & (values[a,:,None]>0) & (values[b,None,:]>0)
    if not keep.any():
        return None
    predictions = slopes[keep,None]*positions + intercepts[keep,None]
    distances = abs(predictions[:,:,None]-values)
    nearest = distances.argmin(axis=2)
    residual = np.take_along_axis(distances,nearest[:,:,None],axis=2)[:,:,0]
    tol = max(2.,pitch*.024)
    scores = np.maximum(0.,1-(residual/tol)**2).sum(axis=1)
    best = scores.argmax()
    if scores[best] < len(positions)*.52:
        return None
    supported = residual[best] < tol
    points = positions[supported]
    if np.ptp(points) < .63*np.ptp(positions):
        return None
    readings = values[np.nonzero(supported)[0],nearest[best,supported]]
    model = np.polyfit(points,readings,1)
    # Keep smooth print curvature supported at adjacent strips; extrapolate only
    # the fitted slope beyond the last reading.
    return model, points, readings-np.polyval(model,points)


def _at(trace, position):
    model, coords, offsets = trace
    return np.polyval(model,position) + np.interp(position,coords,offsets)


def _ruled_axis(image, seeds, transverse):
    """Find repeated light ink on a common ground, including the closing rule.

    The cloth margin can have a stronger contrast than the white ink. Require
    interior rules across most strips and measure the repeat at each strip
    before looking for the outer rules. This also tracks gently tilted cloth.
    """
    pitch = np.median(np.diff(seeds))
    positions, profiles = _profiles(image, transverse, pitch, False)
    if len(positions) < 4:
        return None
    internal = []
    for seed in seeds[1:-1]:
        edge = _trace(positions, profiles, seed, .18 * pitch, pitch)
        if edge is None or len(edge[1]) < .8 * len(positions):
            return None
        internal.append(edge)
    readings = np.array([_at(edge, positions) for edge in internal])
    intervals = np.diff(readings, axis=0)
    step = np.median(intervals, axis=0)
    if (np.max(abs(step / pitch - 1)) > .06
            or np.max(abs(intervals - step)) > .025 * pitch):
        return None

    ends, ambiguous = [], []
    radius = max(3, round(.035 * pitch))
    offsets = np.arange(-radius, radius + 1)
    for index, expected in enumerate((readings[0] - step, readings[-1] + step)):
        locations = np.rint(expected).astype(int)[:, None] + offsets
        # Never sample across an image edge or let a clipped search look certain.
        supported = locations.min() >= 0 and locations.max() < profiles.shape[1]
        if supported:
            band = np.take_along_axis(profiles, locations, axis=1)
            peaks = band.argmax(axis=1)
            strengths = band.max(axis=1)
            good = (strengths > 4) & (peaks > 0) & (peaks < len(offsets) - 1)
            separate = abs(offsets[None, :] - offsets[peaks, None]) > max(3, .015 * pitch)
            rival = np.max(np.where(separate, band, 0), axis=1)
            supported = (good.mean() >= .75 and np.ptp(positions[good]) >= .70 * np.ptp(positions)
                         and np.ptp(offsets[peaks[good]]) < max(4, .025 * pitch)
                         and np.mean(rival > np.maximum(4, strengths * .55)) < .35)
        if supported:
            points = positions[good]
            values = locations[np.flatnonzero(good), peaks[good]]
        else:
            # The interior repeat gives a provisional position, never a green
            # light for the cells touching this unconfirmed boundary.
            ambiguous.append(index)
            points, values = positions, expected
        model = np.polyfit(points, values, 1)
        ends.append((model, points, values - np.polyval(model, points)))
    return [ends[0], *internal, ends[1]], ambiguous


def _axis(image, seeds, transverse, colour_step):
    pitch = np.median(np.diff(seeds))
    positions, profiles = _profiles(image, transverse, pitch, colour_step)
    if len(positions)<4:
        return None
    radius = pitch*(.09 if colour_step else .42)
    internal = [_trace(positions,profiles,v,radius,pitch) for v in seeds[1:-1]]
    if len(internal)<2 or any(edge is None for edge in internal):
        return None
    middle = np.mean(positions)
    anchors = np.array([_at(edge,middle) for edge in internal])
    step = np.median(np.diff(anchors))
    if abs(step/pitch-1)>.20 or max(abs(np.diff(anchors)/step-1))>.075:
        return None
    ends = [_trace(positions,profiles,v,step*.08,pitch)
            for v in (anchors[0]-step,anchors[-1]+step)]
    # At a tilted outer edge the expected coordinate can shift substantially
    # across the panel. Compare strips in coordinates of the adjacent divisions.
    for i, edge in enumerate(ends):
        if edge is not None:
            continue
        adjacent, neighbour = internal[:2] if i == 0 else internal[-1:-3:-1]
        predicted = 2 * _at(adjacent, positions) - _at(neighbour, positions)
        offsets = np.arange(-round(step * .09), round(step * .09) + 1)
        origins = np.rint(predicted).astype(int) + offsets[0]
        indices = origins[:, None] + np.arange(len(offsets))
        if indices.min() < 0 or indices.max() >= profiles.shape[1]:
            continue
        band = np.take_along_axis(profiles, indices, axis=1)
        local = _trace(positions, band, -offsets[0], step * .085, pitch)
        if local is not None:
            _, points, _ = local
            readings = _at(local, points) + np.interp(points, positions, origins)
            model = np.polyfit(points, readings, 1)
            ends[i] = model, points, readings - np.polyval(model, points)
    if colour_step and any(edge is None for edge in ends):
        _, raw = _profiles(image,transverse,pitch,'intensity')
        for i,expect in enumerate((anchors[0]-step,anchors[-1]+step)):
            if ends[i] is None:
                ends[i] = _trace(positions,raw,expect,step*.065,pitch)
    if colour_step:
        for i,edge in enumerate(ends):
            if edge is not None:
                continue
            adjacent, neighbour = internal[:2] if i==0 else internal[-1:-3:-1]
            predicted = 2*_at(adjacent,positions)-_at(neighbour,positions)
            offsets = np.arange(-round(step*.045),round(step*.045)+1)
            indices = np.rint(predicted[:,None]+offsets).astype(int)
            if indices.min()<0 or indices.max()>=profiles.shape[1]:
                continue
            bands = np.take_along_axis(raw,indices,axis=1)
            peaks = bands.argmax(axis=1)
            strength = bands.max(axis=1)-np.median(bands,axis=1)
            good = (strength>6) & (peaks>0) & (peaks<len(offsets)-1)
            if good.sum() >= 4 and good.mean() >= .6 and np.ptp(positions[good]) > .6*np.ptp(positions):
                readings = indices[np.nonzero(good)[0],peaks[good]]
                model = np.polyfit(positions[good],readings,1)
                residuals = readings - np.polyval(model, positions[good])
                wide_support = good.mean() >= .67 and np.ptp(positions[good]) > .7*np.ptp(positions)
                if wide_support or max(abs(residuals)) <= step * .025:
                    ends[i] = model, positions[good], residuals
    estimated = [index for index,edge in enumerate(ends) if edge is None]
    if estimated:
        if len(estimated) > 1:
            return None
        # Include the observed outer divider when checking the repeat distance.
        observed = [edge for edge in [ends[0], *internal, ends[1]] if edge is not None]
        if len(observed) < 4:
            return None
        intervals = np.diff([_at(edge, middle) for edge in observed])
        if max(abs(intervals - np.median(intervals))) > step * .025:
            return None
        index = estimated[0]
        adjacent, neighbour = internal[:2] if index==0 else internal[-1:-3:-1]
        expected = 2*_at(adjacent,positions)-_at(neighbour,positions)
        model = np.polyfit(positions,expected,1)
        ends[index] = (model,positions,expected-np.polyval(model,positions))
    traces = [ends[0],*internal,ends[1]]
    for position in (positions[0],middle,positions[-1]):
        spacing = np.diff([_at(edge,position) for edge in traces])
        if max(abs(spacing/step-1))>.09:
            return None
    return traces, estimated


def review_grid(image, grid):
    """Cross-check both axes of a complete panel. Abstain on weak observations."""
    if grid is None or grid.source == 'manual' or not (3<=grid.rows<=12 and 3<=grid.columns<=12):
        return grid
    height,width = image.shape[:2]
    # Keep strip lengths bounded even for high-resolution scans. Slicing is a
    # view; only the narrow strips are copied. Scale all accepted vertices back.
    stride = (max(height,width)+4095)//4096
    if stride > 1:
        from .analysis_frame import scale_grid
        small_grid = scale_grid(grid, 1/stride, 1/stride)
        reviewed = review_grid(image[::stride,::stride], small_grid)
        return grid if reviewed is small_grid else scale_grid(reviewed,stride,stride)
    xs,ys = np.asarray(grid.x_lines_px),np.asarray(grid.y_lines_px)
    # Only whole projected sections can be verified. A marginal sliver cannot
    # supply another column. Keep every existing candidate for independent review.
    xs = xs[(xs>=-1)&(xs<=width+1)]
    ys = ys[(ys>=-1)&(ys<=height+1)]
    if min(len(xs),len(ys))<4 or min(np.min(np.diff(xs)),np.min(np.diff(ys))) < 20:
        return grid
    patterned = grid.source=='printed'
    columns = _ruled_axis(image.transpose(1,0,2), xs, ys) if patterned else None
    rows = _ruled_axis(image, ys, xs) if columns is not None else None
    # Interior dividers alone do not establish that the panel has a printed
    # perimeter. Require at least two observed closing rules.
    ruled = rows is not None and len(columns[1]) + len(rows[1]) <= 2
    if not ruled:
        columns = _axis(image.transpose(1,0,2),xs,ys,patterned)
        rows = _axis(image,ys,xs,patterned) if columns is not None else None
    colour_fallback = (columns is None or rows is None) and grid.source == 'local_contrast' and bool(grid.cell_regions_px)
    if colour_fallback:
        # A first pass based on motifs can also occur on a panel where the
        # boundaries are changes of background colour instead of fine lines.
        columns = _axis(image.transpose(1,0,2), xs, ys, True)
        rows = _axis(image, ys, xs, True) if columns is not None else None
    if columns is None or rows is None:
        return grid
    columns, uncertain_x = columns
    rows, uncertain_y = rows
    notes, ambiguous = [], []
    for ends,names in ((uncertain_x,('left','right')),(uncertain_y,('top','bottom'))):
        for end in ends:
            notes.append(f'Estimated {names[end]} outer print boundary; verify that edge')
            if ruled:
                ambiguous.append(names[end])
    vertices = np.empty((len(rows),len(columns),2))
    for r,row in enumerate(rows):
        for c,column in enumerate(columns):
            x = xs[c]
            for _ in range(3):
                y = _at(row,x)
                x = _at(column,y)
            vertices[r,c] = x,_at(row,x)
    regions,centres = [],[]
    for r in range(len(rows)-1):
        for c in range(len(columns)-1):
            poly = vertices[[r,r,r+1,r+1],[c,c+1,c+1,c]]
            if not cv2.isContourConvex(poly.astype(np.float32)):
                return grid
            a,b = poly[2]-poly[0],poly[1]-poly[3]
            scale = np.linalg.solve(np.column_stack((a,b)),poly[1]-poly[0])[0]
            regions.append(tuple(map(tuple,poly)))
            centres.append(tuple(poly[0]+scale*a))
    # Keep existing verified geometry for sub-pixel differences on straight panels.
    # A significant displacement or coherent inclination warrants a replacement.
    from .logical_layout import layout_from_panel_grid
    old = layout_from_panel_grid([],grid)
    if len(columns)==grid.columns+1 and len(rows)==grid.rows+1:
        previous = np.array([old.position(c,r) for r in range(grid.rows) for c in range(grid.columns)])
        movement = np.linalg.norm(np.asarray(centres)-previous,axis=1)
        pitch = min(np.median(np.diff(xs)),np.median(np.diff(ys)))
        # A local edge can wander within its measurement error. Change a whole
        # layout only for repeated offsets or a tilt large enough to move a cut
        # corner outside that error band.
        uncertainty = max(1.5, grid.boundary_uncertainty_px or .008 * pitch)
        tilt = (np.median([e[0][0] for e in rows])-np.median([e[0][0] for e in columns]))/2
        displaced = np.quantile(movement,.90) > max(.04*pitch, 2*uncertainty)
        # Divisions spanning the whole panel measure a common inclination more
        # precisely than the edge of a single cell. Require agreement across
        # several independent dividers before resolving a small angle.
        def slope_scatter(edges):
            slopes = np.asarray([edge[0][0] for edge in edges])
            return np.median(abs(slopes - np.median(slopes)))
        scatter = max(slope_scatter(rows), slope_scatter(columns))
        span = min(np.ptp(xs), np.ptp(ys))
        resolved_tilt = abs(tilt) > max(2 * uncertainty / span, 1.5 * scatter)
        # If the two detectors disagree on the type of divider, colour changes
        # alone are insufficient to displace an existing measured layout. Rows
        # and columns must also corroborate a common rotation of the cloth.
        if colour_fallback and not resolved_tilt:
            return grid
        if ruled:
            # A single side may be wrong even if most centres barely move.
            previous_regions = np.asarray(old.cell_regions_px)
            boundary_shift = np.linalg.norm(np.asarray(regions) - previous_regions, axis=2)
            displaced = bool(ambiguous) or np.max(boundary_shift) > max(3., .018 * pitch)
        if not displaced and abs(tilt)*pitch/2 <= uncertainty and not resolved_tilt:
            return grid
    return PanelGrid(tuple(vertices[:,:,0].mean(axis=0)),tuple(vertices[:,:,1].mean(axis=1)),
                     max(grid.confidence,.9),'verified_print',cell_regions_px=tuple(regions),
                     cell_centers_px=tuple(centres),review_reasons=tuple(notes),
                     ambiguous_edges=tuple(ambiguous),boundary_uncertainty_px=max(2.,np.median(np.diff(xs))*.012))
