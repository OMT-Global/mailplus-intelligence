"""Explicit local classification rules and read-only impact reports."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from contextlib import closing
from email.utils import parseaddr
from pathlib import Path
from types import MappingProxyType

from .classifier import LANE_RULES

_LANES = {lane for lane, _ in LANE_RULES} | {"ignore_noise", "review_needed"}
RULE_CODE = re.compile(r"personal:v[1-9][0-9]{0,5}:r[1-9][0-9]{0,5}")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
RuleMap = Mapping[tuple[str, str], tuple[str, str]]


@dataclass(frozen=True)
class RuleSet:
    version: int | None
    entries: RuleMap = field(repr=False)

    def summary(self) -> dict:
        return {"enabled": self.version is not None, "version": self.version, "count": len(self.entries)}


def describe_rules(summary: dict) -> str:
    if not summary["enabled"]:
        return "rules: disabled"
    return f"rules: version={summary['version']} count={summary['count']}"


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _number(value):
    return type(value) is int and 1 <= value <= 999999


def load_rules(path: str) -> RuleSet:
    """Validate the whole ruleset without rendering any operator values."""
    try:
        file = Path(path)
        if not file.is_file() or file.stat().st_size > 65536:
            raise ValueError
        data = json.loads(file.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        if not isinstance(data, dict) or set(data) != {"version", "rules"}:
            raise ValueError
        if not _number(data["version"]) or not isinstance(data["rules"], list):
            raise ValueError
        rules, ids = {}, set()
        for entry in data["rules"]:
            if not isinstance(entry, dict) or set(entry) != {"id", "match", "value", "lane"}:
                raise ValueError
            kind, lane, value, rid = (entry[k] for k in ("match", "lane", "value", "id"))
            if not _number(rid) or rid in ids or not isinstance(value, str):
                raise ValueError
            if kind not in ("sender", "domain", "label") or lane not in ("vip", "project"):
                raise ValueError
            value = value.strip().lower()
            if not value or len(value) > 254 or (kind, value) in rules:
                raise ValueError
            if kind == "sender" and not re.fullmatch(r'[^\s@<>,;]+@[^\s@]+', value):
                raise ValueError
            if kind != "label" and not _DOMAIN.fullmatch(value.split("@")[-1] if kind == "sender" else value):
                raise ValueError
            if kind == "label" and lane != "project":
                raise ValueError
            rules[kind, value] = lane, f"personal:v{data['version']}:r{rid}"
            ids.add(rid)
        return RuleSet(data["version"], MappingProxyType(rules))
    except (OSError, ValueError, RecursionError):
        raise ValueError("invalid local rule file, check version, fields and duplicate IDs or matches") from None


def active_rules() -> RuleSet:
    path = os.environ.get("MPI_RULES_FILE")
    return load_rules(path) if path else RuleSet(None, MappingProxyType({}))


def match_rule(rules: RuleMap, sender: str, labels, lane: str, suppression: str):
    if not rules or suppression != "allow" or lane == "ignore_noise":
        return None
    names = {name.strip().lower() for name in labels}
    if "project" in names:
        return None
    address = parseaddr(sender)[1].lower()
    exact = rules.get(("sender", address))
    if exact:
        return exact
    for name in sorted(names):
        if ("label", name) in rules:
            return rules["label", name]
    if address.count("@") == 1:
        return rules.get(("domain", address.split("@")[1]))
    return None


_BASE_LANES = {f"classification:{lane}_metadata_rule": lane for lane, _ in LANE_RULES}
_BASE_LANES.update({
    "classification:no_rule_match": "review_needed",
    "classification:noise_suppression": "ignore_noise",
})


def _before_personal_rule(lane, eligible, action, reasons):
    """Recover the original decision without reclassifying private metadata."""
    codes = reasons.split(",")
    if not any(RULE_CODE.fullmatch(code) for code in codes):
        return lane, bool(eligible)
    classified = [code for code in codes if code.startswith("classification:")]
    if len(classified) != 1 or classified[0] not in _BASE_LANES:
        raise ValueError("cannot preview: missing or ambiguous saved classification")
    base = "project" if "project-operator-override" in codes else _BASE_LANES[classified[0]]
    return base, action == "allow" and base not in {"ignore_noise", "review_needed"}


def preview(database: str, path: str, folder: str | None, limit: int) -> dict:
    rules = load_rules(path)
    if not 1 <= limit <= 100:
        raise ValueError("sample limit must be between 1 and 100")
    counts, sample = Counter(), []
    eligibility_changes = 0
    excluded = 0
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute("""
            SELECT m.id,
                   (SELECT CASE WHEN count(*) = 1 THEN min(p.email) END
                    FROM message_participants mp
                    LEFT JOIN participants p ON p.id = mp.participant_id
                    WHERE mp.message_id = m.id AND mp.role = 'from'),
                   d.lane, d.suppression_action, d.extraction_eligible, d.reason_codes,
                   (SELECT json_group_array(l.name) FROM message_labels ml
                    JOIN labels l ON l.id = ml.label_id WHERE ml.message_id = m.id)
            FROM messages m JOIN mailboxes b ON b.id = m.mailbox_id
            LEFT JOIN ingest_decisions d ON d.locator_export_id = m.locator_export_id
            WHERE (d.source_state = 'present' OR d.locator_export_id IS NULL)
              AND (? IS NULL OR b.folder_path = ?)
            ORDER BY m.id
        """, (folder, folder))
        for mid, sender, lane, action, eligible, reasons, labels in rows:
            if lane is None or sender is None:
                excluded += 1
                continue
            if lane not in _LANES:
                lane = "unknown"
            base, allowed = _before_personal_rule(lane, eligible, action, reasons)
            match = match_rule(rules.entries, sender, json.loads(labels), base, action)
            proposed = match[0] if match else base
            eligibility_changes += int(bool(eligible) != (match is not None or allowed))
            counts[lane, proposed] += 1
            if match:
                if len(sample) < limit:
                    sample.append({"reference": f"m{mid}", "rule": match[1]})
    return {
        "rules": rules.summary(),
        "excluded": excluded,
        "total": sum(counts.values()), "eligibility_changes": eligibility_changes,
        "transitions": [{"old": a, "new": b, "count": n} for (a, b), n in sorted(counts.items())],
        "sample": sample,
    }
