"""Universe configuration loader."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class UniverseConfig:
    top_n: int
    inactive_after_empty: int
    etfs: list[str]
    sector_etfs: list[str]
    aliases: dict[str, str] = field(default_factory=dict)


def load_universe_config(path: Path) -> UniverseConfig:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    etfs: list[str] = []
    for key in ("index_etfs", "leveraged_etfs", "sector_etfs", "asset_etfs"):
        etfs.extend(raw.get(key, []))
    return UniverseConfig(
        top_n=int(raw["top_n"]),
        inactive_after_empty=int(raw["inactive_after_empty"]),
        etfs=etfs,
        sector_etfs=list(raw.get("sector_etfs", [])),
        aliases=dict(raw.get("aliases", {})),
    )
