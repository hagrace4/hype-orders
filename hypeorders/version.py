"""Release version: the repo's VERSION file is the single source (SemVer, tagged vX.Y.Z by CI)."""
from __future__ import annotations

import os

_HERE = os.path.dirname(os.path.abspath(__file__))
# repo checkout: ../VERSION; container image: /app/VERSION (same relative layout)
VERSION_PATH = os.path.join(os.path.dirname(_HERE), "VERSION")


def read_version(path: str = VERSION_PATH) -> str:
    try:
        with open(path) as fh:
            return fh.read().strip() or "0.0.0+unknown"
    except OSError:
        return "0.0.0+unknown"


__version__ = read_version()
