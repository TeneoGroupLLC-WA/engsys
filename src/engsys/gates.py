"""Read the gate thresholds from a checkout's ``ci/gates.toml``.

The scoring commands read the file of the checkout that ``--trusted`` names. Without one,
``coverage`` reads the file of the checkout that engsys runs from, which needs an
editable install.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from .evidence import EvidenceError

SETTINGS = Path(__file__).resolve().parents[2] / "ci" / "gates.toml"


def threshold(name: str, settings: Path = SETTINGS) -> int:
    """Return a whole-percent threshold, failing closed on any missing or invalid value."""
    try:
        data = tomllib.loads(settings.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise EvidenceError(
            f"Cannot read the gate thresholds in {settings}. "
            "Give --trusted a checkout that holds this file, or run engsys from a checkout "
            "installed in editable mode."
        ) from error
    table = data.get("thresholds")
    value = table.get(name) if isinstance(table, dict) else None
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 100:
        raise EvidenceError(f"The {name} threshold must be a whole percentage from 1 to 100.")
    return value
