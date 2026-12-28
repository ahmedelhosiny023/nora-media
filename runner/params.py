"""Small, strict parameter helpers. Reject rather than silently truncate."""
from registry import ToolError


def text(params, key, default=None, max_len=4000):
    v = params.get(key)
    if v is None or v == "":
        if default is None:
            raise ToolError("missing parameter: %s" % key)
        return default
    if not isinstance(v, str):
        v = str(v)
    if len(v) > max_len:
        raise ToolError("%s is longer than %d characters" % (key, max_len))
    return v


def num(params, key, default=None, lo=None, hi=None, integer=False):
    v = params.get(key)
    if v is None or v == "":
        if default is None:
            raise ToolError("missing parameter: %s" % key)
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ToolError("%s must be a number" % key)
    if integer:
        f = int(round(f))
    if lo is not None and f < lo:
        raise ToolError("%s must be at least %s" % (key, lo))
    if hi is not None and f > hi:
        raise ToolError("%s must be at most %s" % (key, hi))
    return f


def choice(params, key, allowed, default=None):
    v = params.get(key)
    if v is None or v == "":
        if default is None:
            raise ToolError("missing parameter: %s" % key)
        return default
    v = str(v).strip().lower()
    if v not in allowed:
        raise ToolError("%s must be one of: %s" % (key, ", ".join(allowed)))
    return v


def flag(params, key, default=False):
    v = params.get(key)
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def opt_num(params, key, lo=None, hi=None, integer=False):
    """Like num() but returns None when the parameter is absent."""
    v = params.get(key)
    if v is None or v == "":
        return None
    return num(params, key, lo=lo, hi=hi, integer=integer)
