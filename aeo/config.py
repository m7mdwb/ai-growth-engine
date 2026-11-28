"""Load the measurement contract in config/queries.yaml and fingerprint it.

Two runs with different `query_set_hash` values measured different things, so the
trend line breaks between them instead of joining them.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
# AEO_CONFIG and AEO_DB let a second brand's contract and its results stay apart from the shipped ones.
CONFIG_PATH = Path(os.getenv("AEO_CONFIG") or ROOT / "config" / "queries.yaml")
# AEO_DB lets a throwaway database (tests, a local regression run) stay apart from the working one.
DB_PATH = Path(os.getenv("AEO_DB") or ROOT / "data" / "aeo.db")


def short_hash(obj) -> str:
    blob = json.dumps(obj, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class Query:
    id: str
    text: str
    intent: str
    benchmark: bool = True   # False = branded control: asked and shown, never counted


@dataclass
class Config:
    raw: dict
    queries: list[Query] = field(default_factory=list)

    @property
    def brand(self) -> dict:
        return self.raw["brand"]

    @property
    def brand_name(self) -> str:
        return self.brand["name"]

    @property
    def brand_aliases(self) -> list[str]:
        return list(self.brand.get("aliases", []))

    @property
    def ambiguous(self) -> list[dict]:
        return list(self.brand.get("ambiguous", []))

    @property
    def owned_domains(self) -> list[str]:
        return [d.lower() for d in self.raw.get("domains", {}).get("owned", [])]

    @property
    def source_kinds(self) -> dict[str, list[str]]:
        """Kind of source -> domains, for the source-gap lookup. Unlisted domains are editorial."""
        kinds = self.raw.get("domains", {}).get("source_kinds", {}) or {}
        return {k: [d.lower() for d in v] for k, v in kinds.items()}

    @property
    def competitors(self) -> list[dict]:
        """Seeds as {name, aliases}. A bare string in the YAML is its own only alias."""
        out = []
        for c in self.raw.get("competitor_seeds", []):
            if isinstance(c, str):
                c = {"name": c}
            out.append({"name": c["name"], "aliases": list(c.get("aliases") or [c["name"]])})
        return out

    @property
    def benchmark_ids(self) -> set[str]:
        return {q.id for q in self.queries if q.benchmark}

    @property
    def engines(self) -> dict:
        return self.raw.get("engines", {})

    def engine_enabled(self, name: str) -> bool:
        return bool(self.engines.get(name, {}).get("enabled"))

    def engine_live(self, name: str) -> bool:
        return bool(self.engines.get(name, {}).get("live"))

    @property
    def run(self) -> dict:
        return self.raw.get("run", {})

    @property
    def repeats(self) -> int:
        return int(self.run.get("repeats", 1))

    @property
    def repeat_subset(self) -> int | None:
        v = self.run.get("repeat_subset")
        return int(v) if v is not None else None

    def repeats_for(self, query: Query) -> int:
        """The first `repeat_subset` queries are sampled `repeats` times, the rest once."""
        if self.repeat_subset is None:
            return self.repeats
        idx = [q.id for q in self.queries].index(query.id)
        return self.repeats if idx < self.repeat_subset else 1

    @property
    def score_components(self) -> dict:
        return dict(self.raw.get("score", {}).get("components", {}))

    @property
    def rank_floor(self) -> int:
        return int(self.raw.get("score", {}).get("rank_floor", 5))

    @property
    def score_hash(self) -> str:
        """Re-weighting the score breaks the score trend, not the measurement trend."""
        return short_hash({"components": self.score_components, "rank_floor": self.rank_floor})

    @property
    def query_set_hash(self) -> str:
        """Everything that changes what a count means: queries, brand rules, seeds, owned domains."""
        return short_hash({
            "queries": [(q.id, q.text, q.benchmark) for q in self.queries],
            "brand": {k: v for k, v in self.brand.items() if k != "description"},
            "competitor_seeds": self.competitors,
            "owned": self.owned_domains,
        })


def load(path: Path | None = None) -> Config:
    raw = yaml.safe_load((path or CONFIG_PATH).read_text(encoding="utf-8"))
    cfg = Config(raw=raw)
    cfg.queries = [
        Query(id=q["id"], text=q["text"], intent=q.get("intent", "unclassified"),
              benchmark=bool(q.get("benchmark", True)))
        for q in raw.get("queries", [])
    ]
    return cfg


def env(name: str) -> str | None:
    v = os.getenv(name)
    return v.strip() if v and v.strip() else None
