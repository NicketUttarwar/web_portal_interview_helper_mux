"""The keep fraction the public site sends with a YouTube URL."""

from __future__ import annotations

import json
from pathlib import Path

FILE_DEFAULT = 0.65


def read_product_default(product_dir: Path) -> float:
    """Read ``analysis.delivery_brief.ideal_fraction_of_source`` once.

    A missing file or key is ``0.65``. Callers keep the returned number and
    do not re-read the file on later ticks.
    """
    path = product_dir / "config" / "app.defaults.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        delivery = document["analysis"]["delivery_brief"]
        return float(delivery["ideal_fraction_of_source"])
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return FILE_DEFAULT


def clamp_fraction(value: object, fallback: float) -> float:
    """Keep a visitor fraction inside 0.10–1.00. Anything else is the fallback."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    if number < 0.10 or number > 1.00:
        return fallback
    return number


def format_fraction(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"
