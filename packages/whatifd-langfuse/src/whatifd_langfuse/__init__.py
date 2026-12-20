"""Langfuse TraceSource using a bounded Observations v2 snapshot."""

from importlib.metadata import PackageNotFoundError, version

from whatifd_langfuse.source import LangfuseTraceSource

try:
    __version__ = version("whatifd-langfuse")
except PackageNotFoundError:
    # Editable / source-only install pre-`pip install`; sentinel
    # mirrors the root whatifd pattern so consumers reading the
    # version know they're in a non-installed context.
    __version__ = "0.0.0+unknown"

__all__ = [
    "LangfuseTraceSource",
    "__version__",
]
