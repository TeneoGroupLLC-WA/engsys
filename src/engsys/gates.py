"""Read the gate thresholds from ``ci/gates.toml`` in the checkout engsys runs from.

engsys is a repository tool: it runs from an editable install of a checkout, never from
a built wheel, so its settings come from the same reviewed tree as its code.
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
            "Run engsys from a repository checkout, installed in editable mode."
        ) from error
    table = data.get("thresholds")
    value = table.get(name) if isinstance(table, dict) else None
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 100:
        raise EvidenceError(f"The {name} threshold must be a whole percentage from 1 to 100.")
    return value
