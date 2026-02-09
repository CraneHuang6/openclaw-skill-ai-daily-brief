from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class RawItem:
    source_id: str
    source_name: str
    source_homepage: str
    title: str
    url: str
    published_at: Optional[str] = None
    summary: str = ""
    heat: str = ""
    raw_meta: Dict[str, str] = field(default_factory=dict)


@dataclass
class SourceResult:
    source_id: str
    source_name: str
    items: List[RawItem]
    status: str
    error: str = ""
    note: str = ""
