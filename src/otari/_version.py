"""Version of the installed Otari SDK."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("otari")
except PackageNotFoundError:
    __version__ = "0.74.0"
