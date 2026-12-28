"""Pure bounding-box selection for the legacy Elite Dangerous simulator HUD."""
from math import isfinite
from numbers import Real

def _finite_real(x):
    return isinstance(x, Real) and not isinstance(x, bool) and isfinite(x)

def select_legacy_detections(detections, image_shape, allowed_classes):
    """Return one valid best per declared class, or None on ambiguous top ties.

    The legacy model provides axis-aligned rectangular quads in crop coordinates.
    Equal-score duplicates with identical geometry are harmless. Equal-score
    conflicting boxes are not resolved by result order, and stop this observation.
    """
    height, width = image_shape[:2]
    allowed = frozenset(allowed_classes)
    best = {}
    conflicts = set()
    for detection in detections if detections is not None else ():
        try:
            label = detection.class_name
            if label not in allowed:
                continue
            score = detection.match_pct
            quad = detection.bounding_quad
            if not _finite_real(score) or score <= 0 or score > 1:
                continue
            # Validate every vertex first: min/max may otherwise conceal a NaN.
            points = tuple(tuple(p) for p in quad.to_list())
            if len(points) != 4 or any(len(p) != 2 or not all(_finite_real(v) for v in p) for p in points):
                continue
            l, t, r, b = quad.left, quad.top, quad.right, quad.bottom
            if not all(_finite_real(v) for v in (l, t, r, b)):
                continue
            if not (0 <= l < r <= width and 0 <= t < b <= height):
                continue
            # All legacy boxes come from Quad.from_rect; reject a malformed quad.
            if set(points) != {(l,t), (r,t), (r,b), (l,b)}:
                continue
            key = (l, t, r, b)
        except (AttributeError, TypeError, ValueError, OverflowError):
            continue
        previous = best.get(label)
        if previous is None or score > previous[0]:
            best[label] = (score, key, detection)
            conflicts.discard(label)
        elif score == previous[0] and key != previous[1]:
            conflicts.add(label)
    if conflicts:
        return None
    return [best[label][2] for label in sorted(best)]
