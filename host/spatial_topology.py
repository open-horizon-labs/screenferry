"""Place virtual displays on connected Hyprland monitor edges."""

import heapq
import math


_Rect = tuple[int, int, int, int]
_Layout = dict[int, _Rect]


def _seam(a, b):
    """Fraction of the shorter edge available for crossing; negative on collision."""
    x, y, w, h = a
    u, v, s, t = b
    dx = min(x + w, u + s) - max(x, u)
    dy = min(y + h, v + t) - max(y, v)
    if dx > 0 and dy > 0:
        return -1
    if dx == 0 and dy > 0:
        return dy / min(h, t)
    if dy == 0 and dx > 0:
        return dx / min(w, s)
    return 0


def _positions(rect, anchors, blocked):
    """Align centers or ends, retain an existing offset, or slide past an obstacle."""
    x, y, w, h = rect
    xs, ys = {x}, {y}
    for u, v, s, t in blocked:
        xs.update((u - w, u + s))
        ys.update((v - h, v + t))
    positions = set()
    for u, v, s, t in anchors:
        for left in (u - w, u + s):
            for top in ys | {v, v + (t - h) // 2, v + t - h}:
                positions.add((left, top, w, h))
        for top in (v - h, v + t):
            for left in xs | {u, u + (s - w) // 2, u + s - w}:
                positions.add((left, top, w, h))
    return positions


def adjacent(current: _Rect, size: tuple[int, int], screens: list[_Rect]) -> tuple[int, int]:
    """Keep the touching edge across resizes, or snap a detached display to the nearest free edge."""
    x, y, old_w, old_h = current
    if not screens:
        return x, y
    w, h = size
    for left, top, width, height in screens:
        if _seam(current, (left, top, width, height)) <= 0:
            continue
        if x + old_w == left or x == left + width:
            if x + old_w == left:
                x = left - w
            if abs(2 * (y - top) + old_h - height) <= 1:
                y = top + (height - h) // 2
        else:
            if y + old_h == top:
                y = top - h
            if abs(2 * (x - left) + old_w - width) <= 1:
                x = left + (width - w) // 2
        break
    rect = (x, y, w, h)

    def reachable(candidate):
        seams = [_seam(candidate, other) for other in screens]
        return min(seams) >= 0 and max(seams) >= .25

    if reachable(rect):
        return x, y
    # Allow sliding along a partially blocked edge. Corners alone don't
    # provide a path for the pointer; at least a quarter edge should touch.
    candidates = _positions(rect, screens, screens)
    return min((candidate for candidate in candidates if reachable(candidate)),
               key=lambda r: ((r[0] - x) ** 2 + (r[1] - y) ** 2, r))[:2]


def _direction(a, b):
    dx, dy = a[0] - b[0], a[1] - b[1]
    distance = math.hypot(dx, dy) or 1
    return dx / distance, dy / distance


def _center(rect):
    x, y, w, h = rect
    return x + w / 2, y + h / 2


def _project(rect, anchor, direction):
    """Intersect the measured bearing with a touching edge, not a grid cell."""
    w, h = rect[2:]
    x, y, s, t = anchor
    dx, dy = direction
    if not dx and not dy:
        return None
    # Near a diagonal the dominant axis can flip on every sample. Don't
    # introduce a competing projected edge when the pair already touches.
    if abs(abs(dx) - abs(dy)) < .03 and _seam(rect, anchor) >= .25:
        return None
    # Center separations at edge contact. Ignore small angular jitter and
    # keep at least a quarter of the shorter edge available for crossing.
    if abs(dx) * (h + t) >= abs(dy) * (w + s):
        shift = (w + s) * dy / (2 * abs(dx))
        if abs(shift) < .06 * min(t, h):
            return None
        margin = math.ceil(min(t, h) / 4)
        top = max(margin - h, min(t - margin, round((t - h) / 2 + shift)))
        return (x + s if dx > 0 else x - w, y + top, w, h)
    shift = (h + t) * dx / (2 * abs(dy))
    if abs(shift) < .06 * min(s, w):
        return None
    margin = math.ceil(min(s, w) / 4)
    left = max(margin - w, min(s - margin, round((s - w) / 2 + shift)))
    return (x + left, y + t if dy > 0 else y - h, w, h)


def _extend(plans, i, rects, centers, blocked):
    # Coincident projections (e.g. windows separated only in depth) give no
    # new direction. Preserve their existing bearing rather than packing them.
    directions = {
        j: (_direction(centers[i], centers[j]) if centers[i] != centers[j]
            else _direction(_center(rects[i]), _center(rects[j])))
        for j in plans[0][1]
    }
    for score, layout in plans:
        candidates = _positions(rects[i], layout.values(), blocked)
        for j, anchor in layout.items():
            if projected := _project(rects[i], anchor, directions[j]):
                candidates.add(projected)
        for candidate in sorted(candidates):
            if any(_seam(candidate, b) < 0 for b in blocked):
                continue
            seams = [_seam(candidate, r) for r in layout.values()]
            if min(seams) < 0 or max(seams) < .25:
                continue  # No overlaps, corner-only links or sliver crossings.

            # Compare bearings, not point distances: neither depth nor the gap
            # between visionOS windows belongs in Linux pointer coordinates.
            # Favor broad crossings, then the current position for small jitter.
            fit = score + .12 * sum(seams) + (.025 if candidate == rects[i] else 0)
            center = _center(candidate)
            for j, other in layout.items():
                fit -= math.dist(directions[j], _direction(center, _center(other)))
            yield fit, layout, candidate


def _dock(group, rects, blocked):
    """The desktop wasn't measured. Translate the apps as a unit, never split them."""
    desktop = rects[0]
    shifts = set()
    for r in group.values():
        for x, y, w, h in _positions(r, [desktop], blocked):
            shifts.add((x - r[0], y - r[1]))
    best = result = None
    for dx, dy in shifts:
        moved = {i: (x + dx, y + dy, w, h) for i, (x, y, w, h) in group.items()}
        seams = [_seam(r, desktop) for r in moved.values()]
        if min(seams) < 0 or max(seams) < .25:
            continue
        if any(_seam(r, b) < 0 for r in moved.values() for b in blocked):
            continue
        travel = sum(math.dist(r[:2], rects[i][:2]) for i, r in moved.items())
        rank = (-max(seams), travel, -sum(seams), abs(dx) + abs(dy), dx, dy)
        if best is None or rank < best:
            best, result = rank, {0: desktop, **moved}
    return result


def plan(rects: _Layout, centers: dict[int, tuple[int, int]], blocked: list[_Rect]) -> _Layout:
    """Return a connected layout with the desktop fixed and every mode unchanged."""
    if 0 not in rects or len(rects) > 9 or centers.keys() | {0} != rects.keys():
        raise RuntimeError('Spatial displays changed. Measure the open windows again.')
    if any(w <= 0 or h <= 0 for x, y, w, h in (*rects.values(), *blocked)):
        raise RuntimeError('A display has an invalid size.')
    if any(_seam(rects[0], b) < 0 for b in blocked):
        raise RuntimeError('Another display overlaps the spatial desktop.')
    if len(rects) == 1:
        return rects.copy()

    # Grow from the measured desktop, or from the leftmost app when hidden.
    # Keep alternatives so a locally good edge doesn't block a grid or stack.
    root = 0 if 0 in centers else min(centers, key=lambda i: (centers[i], i))
    plans = [(0, {root: rects[root]})]
    remaining = centers.keys() - {root}
    while remaining:
        placed = plans[0][1]
        # A narrow opening beside the desktop may only fit a smaller app.
        nearest = sorted(remaining, key=lambda k: (min(math.dist(centers[k], centers[j]) for j in placed),
                                                   centers[k], k))
        for i in nearest:
            candidates = _extend(plans, i, rects, centers, blocked if root == 0 else ())
            best = heapq.nlargest(8, candidates, key=lambda item: item[0])
            if best:
                plans = [(score, {**layout, i: r}) for score, layout, r in best]
                remaining.remove(i)
                break
        else:
            raise RuntimeError('No connected arrangement fits around the other displays.')

    for _, layout in plans:
        if root == 0:
            return layout
        docked = _dock(layout, rects, blocked)
        if docked:
            return docked
    raise RuntimeError('No connected arrangement fits around the other displays.')
