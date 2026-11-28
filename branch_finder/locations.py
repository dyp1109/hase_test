"""Normalize configured location aliases before matching published database names."""
import json
import re
import hashlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from branch_finder.logging_utils import log_event

ALIAS_PATH = Path(__file__).resolve().parents[1] / "config" / "location_aliases.json"


def load_aliases():
    return json.loads(load_normalization().config_bytes)


@dataclass(frozen=True)
class NormalizationSnapshot:
    config_bytes: bytes
    pattern: re.Pattern
    replacements: Mapping[str, str]
    sha256: str

    def normalize(self, value: str | None) -> str | None:
        if value is None:
            return None
        return self.pattern.sub(
            lambda match: self.replacements[re.sub(r"\s+", " ", match.group()).casefold()], value.strip())

    def place_name(self, value: str) -> str:
        return " ".join(self.normalize(value).casefold().split())


def load_normalization() -> NormalizationSnapshot:
    # Read once per operation; cache compilation by bytes so edits apply immediately.
    return _normalization_snapshot(ALIAS_PATH.read_bytes())


@lru_cache(maxsize=8)
def _normalization_snapshot(config_bytes):
    replacements = {}
    for group in json.loads(config_bytes).values():
        for canonical, aliases in group.items():
            for alias in [canonical, *aliases]:
                replacements[alias.casefold()] = canonical
    # Longest phrases win: "NT East" must be matched before "NT".
    alternatives = [re.escape(alias).replace(r"\ ", r"\s+")
                    for alias in sorted(replacements, key=len, reverse=True)]
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)
    return NormalizationSnapshot(config_bytes, pattern, MappingProxyType(replacements),
                                 hashlib.sha256(b"place-normalization-v1:" + config_bytes).hexdigest())


def normalize_location(value: str | None, *, snapshot: NormalizationSnapshot | None = None) -> str | None:
    if value is None:
        return None
    return (snapshot if snapshot is not None else load_normalization()).normalize(value)


def location_words(value: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"[^\W_]+", value.casefold())))


def normalize_intent(intent, *, snapshot: NormalizationSnapshot | None = None):
    normalized = intent.model_copy(deep=True, update={"location": normalize_location(intent.location, snapshot=snapshot)})
    if normalized.location != intent.location:
        log_event("location_normalized", changes={"location": {
            "original": intent.location, "normalized": normalized.location}})
    return normalized
