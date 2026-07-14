"""Verification predicate for the publication gate (``agents.publication_gate``).

A note makes a claim and cites the graded attempt (``evidence.attempt``) that
backs it. This module answers one question, purely: *does the evidence in the
note's frontmatter actually match the attempt it cites?* It never writes
anything, never calls an LLM, and never hardcodes a runtime-specific path
(``.claude``, ``.codex``, ...) — everything is parameterized by ``coral_dir``.

:func:`verify_note` returns a :class:`Verdict`. A later task (the wiring/pass
that actually stamps frontmatter) calls this and writes the result back via
``coral.hub.notes.upsert_frontmatter`` as ``coral_verified`` /
``coral_confidence`` / ``coral_reason`` (+ its own ``coral_checked_at``
timestamp — not produced here, since this function is a pure, deterministic
predicate). This module is inert until ``agents.publication_gate`` is true;
nothing here reads that config flag — the caller decides whether to invoke it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from coral.hub.attempts import _attempts_dir, read_attempt
from coral.hub.notes import UNATTRIBUTED_CREATOR, _parse_frontmatter, _parse_note_file, _sort_key
from coral.types import BUDGET_CLASS_REAL

# The evidence keys that must equal Attempt.score (within tolerance) when
# present. ``score_delta`` is deliberately excluded — it's a delta between two
# attempts, not a score, and can't be checked against a single Attempt.
_SCORE_KEYS = ("score", "score_after", "final_score")

# Absolute tolerance for comparing a quoted evidence score against
# Attempt.score. Scores are floats round-tripped through string frontmatter
# (e.g. "0.9752"); this absorbs formatting/precision noise without being loose
# enough to paper over a genuinely wrong number.
_SCORE_TOLERANCE = 5e-5

Confidence = Literal["high", "medium", "low"]
# True/False are real verdicts; "unverifiable" means "we couldn't check this,
# don't demote it" (e.g. it cites an in-flight or unscored attempt).


@dataclass(frozen=True)
class Verdict:
    """Result of :func:`verify_note`.

    Field names map 1:1 onto the frontmatter keys the (later) stamping pass
    writes: ``verified`` -> ``coral_verified``, ``confidence`` ->
    ``coral_confidence``, ``reason`` -> ``coral_reason``.
    """

    verified: bool | Literal["unverifiable"]
    confidence: Confidence
    reason: str


def _unverifiable(reason: str) -> Verdict:
    return Verdict(verified="unverifiable", confidence="medium", reason=reason)


def _resolve_attempt_hash(
    coral_dir: str | Path, prefix: str, island_id: str | int | None
) -> str | None:
    """Resolve a (possibly short) cited hash to the full commit hash on disk.

    Notes cite short hashes (typically 12 chars); attempt records are filed
    as ``<full_commit_hash>.json``. Scans the attempts store for filenames
    whose stem starts with ``prefix``. Exactly one match is required — zero
    or an ambiguous prefix both return ``None`` rather than guessing.
    """
    prefix = str(prefix).strip()
    if not prefix:
        return None
    attempts_dir = _attempts_dir(coral_dir, island_id)
    matches = sorted(
        {p.stem for p in attempts_dir.iterdir() if p.suffix == ".json" and p.stem.startswith(prefix)}
    )
    return matches[0] if len(matches) == 1 else None


def verify_note(
    note_path: str | Path,
    coral_dir: str | Path,
    island_id: str | int | None = None,
) -> Verdict:
    """Verify a note's cited evidence against the attempt store.

    Predicate (short-circuits top to bottom):

    1. No parseable frontmatter -> unverifiable/medium.
    2. No ``evidence.attempt`` cited -> unverifiable/medium ("no evidence
       cited") — a synthesis/open-question note isn't making a checkable
       claim, that's not a failure.
    3. Cited attempt can't be resolved to exactly one hash, is missing,
       unscored (``score is None``), or not real budget
       (``budget_class != "real"``) -> unverifiable/medium. An honest note
       citing an in-flight attempt must not be demoted to "refuted".
    4. ``creator`` != the attempt's ``agent_id`` -> False/low (someone
       claiming credit for another agent's result).
    5. Any of ``evidence.score`` / ``evidence.score_after`` /
       ``evidence.final_score`` present and not numerically equal (within
       ``5e-5``) to the attempt's score -> False/low. ``score_delta`` is
       never checked (it's a delta, not a score). Keys that are absent pass
       vacuously.
    6. Otherwise the evidence checks out -> verified True. If the note
       self-declared ``status: refuted``, that's respected as a *demotion*
       (confidence "low", reason says so) rather than a falsification — an
       honestly-refuted note is still verified, just lower-confidence.
       Otherwise -> True/high.
    """
    note_path = Path(note_path)
    try:
        text = note_path.read_text()
    except OSError as exc:
        return _unverifiable(f"could not read note: {exc}")

    meta, _ = _parse_frontmatter(text)
    if not meta:
        return _unverifiable("no parseable frontmatter")

    evidence = meta.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    attempt_ref = evidence.get("attempt")
    if not attempt_ref:
        return _unverifiable("no evidence cited")

    commit_hash = _resolve_attempt_hash(coral_dir, str(attempt_ref), island_id)
    if commit_hash is None:
        return _unverifiable(f"cited attempt {attempt_ref!r} not found or ambiguous")

    attempt = read_attempt(coral_dir, commit_hash, island_id=island_id)
    if attempt is None or attempt.score is None or attempt.budget_class != BUDGET_CLASS_REAL:
        return _unverifiable(f"cited attempt {attempt_ref!r} is absent, unscored, or not real budget")

    creator = str(meta.get("creator", "") or "").strip()
    if creator != attempt.agent_id:
        return Verdict(
            verified=False,
            confidence="low",
            reason=f"creator {creator!r} does not match attempt agent {attempt.agent_id!r}",
        )

    for key in _SCORE_KEYS:
        if key not in evidence:
            continue
        raw = evidence[key]
        try:
            claimed = float(raw)
        except (TypeError, ValueError):
            return Verdict(
                verified=False,
                confidence="low",
                reason=f"evidence.{key}={raw!r} is not a number",
            )
        if abs(claimed - attempt.score) > _SCORE_TOLERANCE:
            return Verdict(
                verified=False,
                confidence="low",
                reason=f"evidence.{key}={claimed} does not match attempt score {attempt.score}",
            )

    status = str(meta.get("status", "") or "").strip().lower()
    if status == "refuted":
        return Verdict(
            verified=True,
            confidence="low",
            reason="evidence matches attempt; note self-declared refuted",
        )

    return Verdict(verified=True, confidence="high", reason="evidence matches attempt")


# --------------------------------------------------------------------------- #
# Grouping (anti-redundancy) + ranking + index rendering                      #
# --------------------------------------------------------------------------- #
#
# Downstream of verify_note: a later pass calls verify_note() once per note,
# then group_notes()/rank_groups()/render_index() to decide what the served
# index.md looks like. Nothing here writes, calls an LLM, or hardcodes a
# runtime-specific path, matching the rest of this module.


@dataclass(frozen=True)
class Group:
    """A cluster of notes that mechanically make the same claim.

    ``representative`` is the best member to serve in the index; ``see_also``
    are the rest, most-relevant first (same ordering rule as representative
    selection). ``recency`` is the representative's sort datetime
    (frontmatter date, mtime fallback — see ``coral.hub.notes._sort_key``),
    cached here so :func:`rank_groups` and :func:`render_index` don't need to
    re-stat/re-parse the note file.
    """

    representative: Path
    see_also: list[Path]
    recency: datetime


def _verified_rank(verified: bool | Literal["unverifiable"]) -> int:
    """Order verdicts for representative selection: True > "unverifiable" > False."""
    if verified is True:
        return 0
    if verified == "unverifiable":
        return 1
    return 2


def _tag_set(meta: dict[str, Any]) -> set[str]:
    tags = meta.get("tags")
    if isinstance(tags, list):
        return {str(t).strip() for t in tags if str(t).strip()}
    if tags:
        return {s.strip() for s in str(tags).split(",") if s.strip()}
    return set()


def _cited_attempt_key(
    meta: dict[str, Any], coral_dir: str | Path | None, island_id: str | int | None
) -> str | None:
    """The value Rule 1 compares: the resolved full hash, else the raw citation."""
    evidence = meta.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    raw = evidence.get("attempt")
    raw = str(raw).strip() if raw else ""
    if not raw:
        return None
    if coral_dir is not None:
        resolved = _resolve_attempt_hash(coral_dir, raw, island_id)
        if resolved is not None:
            return resolved
    return raw


def group_notes(
    notes: list[tuple[str | Path, dict[str, Any]]],
    verdicts: dict[Path, Verdict],
    coral_dir: str | Path | None = None,
    island_id: str | int | None = None,
) -> list[Group]:
    """Cluster notes that mechanically make the same claim (connected components).

    ``notes`` is ``[(note_path, meta), ...]`` where ``meta`` is the frontmatter
    dict the caller already parsed (e.g. via ``_parse_frontmatter`` — the same
    parse used to drive ``verify_note``), so no note is re-read here. ``verdicts``
    maps each note path to the :class:`Verdict` :func:`verify_note` returned
    for it.

    Two notes merge (transitively) if either:
      - Rule 1: they cite the same attempt — compared as the resolved full
        commit hash when ``coral_dir`` is given and the citation resolves to
        exactly one attempt, else the raw cited string.
      - Rule 2: both have non-empty ``tags`` and the Jaccard overlap of their
        tag sets is >= 0.5.
    """
    paths = [Path(p) for p, _ in notes]
    metas = [m for _, m in notes]
    verdict_map = {Path(k): v for k, v in verdicts.items()}
    n = len(paths)

    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    attempt_keys = [_cited_attempt_key(m, coral_dir, island_id) for m in metas]
    tag_sets = [_tag_set(m) for m in metas]

    for i in range(n):
        for j in range(i + 1, n):
            if attempt_keys[i] is not None and attempt_keys[i] == attempt_keys[j]:
                union(i, j)
                continue
            if tag_sets[i] and tag_sets[j]:
                # Case-sensitive set comparison, consistent with notes.py conventions
                # (e.g. exact `creator` equality) — tags aren't casefolded before compare.
                overlap = len(tag_sets[i] & tag_sets[j]) / len(tag_sets[i] | tag_sets[j])
                if overlap >= 0.5:
                    union(i, j)

    def recency(i: int) -> datetime:
        try:
            mtime = os.path.getmtime(paths[i])
        except OSError:
            mtime = None
        return _sort_key({"date": str(metas[i].get("created", "") or ""), "_mtime": mtime})

    def sort_key(i: int) -> tuple[int, float, str]:
        verdict = verdict_map.get(paths[i])
        rank = _verified_rank(verdict.verified if verdict else "unverifiable")
        return (rank, -recency(i).timestamp(), str(paths[i]))

    components: dict[int, list[int]] = {}
    for i in range(n):
        components.setdefault(find(i), []).append(i)

    groups: list[Group] = []
    for idxs in components.values():
        ordered = sorted(idxs, key=sort_key)
        rep_idx = ordered[0]
        groups.append(
            Group(
                representative=paths[rep_idx],
                see_also=[paths[i] for i in ordered[1:]],
                recency=recency(rep_idx),
            )
        )
    return groups


def _tier(verdict: Verdict | None) -> int:
    """Serving tier: 1 verified/high, 2 unverifiable, 3 verified/low (self-refuted), 4 failed."""
    if verdict is None or verdict.verified == "unverifiable":
        return 2
    if verdict.verified is True:
        return 1 if verdict.confidence == "high" else 3
    return 4


def rank_groups(groups: list[Group], verdicts: dict[Path, Verdict]) -> list[Group]:
    """Order groups for serving: by tier (see :func:`_tier`), most-recent first within a tier."""
    verdict_map = {Path(k): v for k, v in verdicts.items()}

    def key(g: Group) -> tuple[int, float]:
        return (_tier(verdict_map.get(g.representative)), -g.recency.timestamp())

    return sorted(groups, key=key)


_STATUS_LABELS = {1: "verified/high", 2: "unverified", 3: "refuted", 4: "failed"}


def _status_label(verdict: Verdict | None) -> str:
    """Status column wording for the served index: verified/high, unverified,
    refuted, failed.

    Deliberately *not* the same vocabulary as ``notes._publication_status_token``
    (which only distinguishes verified/refuted): the index needs a finer split
    within "verified True" so an honestly self-declared-refuted note whose
    evidence still checks out (tier 3, "refuted") reads differently from a
    note that genuinely failed verification (tier 4, "failed") — see
    :func:`_tier`.
    """
    return _STATUS_LABELS[_tier(verdict)]


_INDEX_HEADER = (
    "<!-- GENERATED by the publication gate (agents.publication_gate). "
    "Do not hand-edit this file — the next verification pass regenerates it "
    "and any manual edits will be lost. -->\n"
    "# Notes Index"
)


def _read_note_for_index(path: Path) -> dict[str, Any]:
    """Parse a note file for index rendering, degrading gracefully if unreadable.

    Mirrors verify_note's defensive posture on unreadable files: a note that
    goes missing between grouping and rendering (deleted, moved, whatever)
    must not crash the index — it falls back to the file's stem as the title
    with no date/creator, rather than letting ``FileNotFoundError`` propagate.
    """
    try:
        return _parse_note_file(path)
    except OSError:
        return {"title": path.stem, "date": "", "creator": ""}


def _relative_link(path: Path, base_dir: Path) -> str:
    """POSIX-style path to ``path``, relative to ``base_dir`` — never absolute."""
    return Path(os.path.relpath(path, base_dir)).as_posix()


def render_index(ranked_groups: list[Group], verdicts: dict[Path, Verdict], base_dir: str | Path) -> str:
    """Render the served ``index.md`` content for a publication-gated notes tree.

    ``base_dir`` is the directory ``index.md`` itself will live in (the served
    notes view root). Every see-also link is rendered as a POSIX-style path
    *relative to* ``base_dir`` (``os.path.relpath`` + forward slashes) —
    never an absolute filesystem path, so the generated file stays portable
    across machines/checkouts/runtimes.

    One line per group representative — date, title, creator, status — with
    the group's remaining members rendered as indented "see also" sublines
    directly under it, linking their actual (relative) file paths. Renders
    ``ranked_groups`` in the order given, so call :func:`rank_groups` first to
    put refuted/failed entries last. A note file that's gone missing since
    grouping degrades gracefully instead of raising — see
    :func:`_read_note_for_index`. Deterministic: the same
    ``ranked_groups``/``verdicts``/``base_dir`` (and unchanged note files on
    disk) always produce the same bytes.
    """
    verdict_map = {Path(k): v for k, v in verdicts.items()}
    base_dir = Path(base_dir)
    lines = [_INDEX_HEADER, ""]
    for group in ranked_groups:
        rep = _read_note_for_index(group.representative)
        status = _status_label(verdict_map.get(group.representative))
        date = rep.get("date", "") or ""
        creator = rep.get("creator") or UNATTRIBUTED_CREATOR
        lines.append(f"- [{date}] {rep['title']} ({creator}) [{status}]")
        for member_path in group.see_also:
            member = _read_note_for_index(member_path)
            link = _relative_link(member_path, base_dir)
            lines.append(f"    - see also: [{member['title']}]({link})")
    return "\n".join(lines) + "\n"
