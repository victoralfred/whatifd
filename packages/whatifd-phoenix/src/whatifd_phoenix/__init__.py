"""Phoenix TraceSource for SDK exports and normalized OpenInference spans."""

from importlib.metadata import PackageNotFoundError, version

from whatifd_phoenix.source import PhoenixTraceSource

try:
    __version__ = version("whatifd-phoenix")
except PackageNotFoundError:
    __version__ = "0.0.0+unknown"

__all__ = [
    "PhoenixTraceSource",
    "__version__",
]
