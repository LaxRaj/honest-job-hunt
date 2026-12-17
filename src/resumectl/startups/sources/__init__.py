"""Free funding sources. Each yields RawItem."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class RawItem:
    source: str                    # sec | news | yc | hn | x | fundable
    item_id: str
    url: str
    title: str
    text: str = ""
    published_at: Optional[str] = None     # ISO date
    structured: dict[str, Any] = field(default_factory=dict)   # facts already known (Form D, YC, Fundable)
