"""Convert a virtual game's projected compass disk to a continuous angular error."""
from math import hypot, asin, degrees, isfinite

def compass_error(x, y, behind):
    if not (isfinite(x) and isfinite(y)):
        raise ValueError("nonfinite compass position")
    r=hypot(x,y)
    if r<1e-8:
        return (0.,180.) if behind else (0.,0.)
    theta=degrees(asin(min(1.,r)))
    if behind: theta=180.-theta
    return theta*y/r,theta*x/r
