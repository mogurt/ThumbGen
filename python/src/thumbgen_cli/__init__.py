"""Python interface to the bundled ThumbGen command-line executable."""

from importlib.metadata import PackageNotFoundError, version as _distribution_version

from ._api import ThumbGenError, batch, binary_path, capabilities, convert, inspect, run, version

try:
    __version__ = _distribution_version("thumbgen-cli")
except PackageNotFoundError:
    __version__ = "0+unknown"

__all__ = [
    "ThumbGenError", "binary_path", "run", "version", "capabilities",
    "inspect", "convert", "batch", "__version__",
]
