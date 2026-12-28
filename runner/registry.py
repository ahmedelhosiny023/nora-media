"""Tool registry, kept in its own module so the entrypoint and the tool
modules share one instance (importing media_job twice would give two)."""


class ToolError(Exception):
    """A problem the user can act on; its text goes back to the app."""


REGISTRY = {}


def tool(name):
    def deco(fn):
        REGISTRY[name] = fn
        return fn

    return deco
