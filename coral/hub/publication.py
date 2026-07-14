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

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from coral.hub.attempts import _attempts_dir, read_attempt
from coral.hub.notes import (
    UNATTRIBUTED_CREATOR,
    _is_user_note,
    _iter_user_note_files,
    _parse_frontmatter,
    _parse_note_file,
    _sort_key,
    upsert_frontmatter,
)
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

    Multi-attempt path (``evidence.attempts`` is a LIST instead of a single
    ``evidence.attempt``, e.g. a framework-authored consolidated note that
    spans several agents' attempts): each entry is a dict like ``{attempt:
    <hash>, score: <num-or-str>}``. Every entry must resolve (same prefix
    resolution as the single-attempt path) to exactly one attempt that is
    real-budget and scored; an entry's ``score``, when present, must match
    that attempt's score within ``_SCORE_TOLERANCE`` — an entry without a
    ``score`` key passes vacuously once its hash resolves (it's citing the
    attempt without making a numeric claim about it, nothing to check). The
    ``creator`` == attempt.agent_id check is SKIPPED entirely in this path —
    a framework aggregate legitimately spans agents, so creator can't be
    checked against any single attempt's agent_id. Verdict: any entry with a
    definite score mismatch -> False/low (checked as entries are scanned, so
    it wins even if a different entry is also unresolvable — a proven-wrong
    number is a stronger signal than "can't check this one"); else, if any
    entry is unresolvable/ambiguous/missing/unscored/not-real-budget ->
    unverifiable/medium; empty list -> unverifiable/medium ("no evidence
    cited"), same as the no-``evidence.attempt`` case. Otherwise all entries
    check out -> True/high, subject to the same self-declared-``refuted``
    demotion as the single-attempt path (a consolidated note is framework-
    authored and isn't expected to self-declare refuted, but the same rule
    is applied uniformly in case it ever does).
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

    attempts_list = evidence.get("attempts")
    if isinstance(attempts_list, list):
        return _verify_note_multi_attempt(attempts_list, meta, coral_dir, island_id)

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


def _verify_note_multi_attempt(
    attempts_list: list[Any],
    meta: dict[str, Any],
    coral_dir: str | Path,
    island_id: str | int | None,
) -> Verdict:
    """The ``evidence.attempts`` (list) path of :func:`verify_note` — see its
    docstring's "Multi-attempt path" section for the full predicate.
    """
    if not attempts_list:
        return _unverifiable("no evidence cited")

    any_unresolvable = False
    for entry in attempts_list:
        if not isinstance(entry, dict):
            any_unresolvable = True
            continue
        raw = entry.get("attempt")
        raw = str(raw).strip() if raw else ""
        if not raw:
            any_unresolvable = True
            continue

        commit_hash = _resolve_attempt_hash(coral_dir, raw, island_id)
        if commit_hash is None:
            any_unresolvable = True
            continue

        attempt = read_attempt(coral_dir, commit_hash, island_id=island_id)
        if attempt is None or attempt.score is None or attempt.budget_class != BUDGET_CLASS_REAL:
            any_unresolvable = True
            continue

        if "score" in entry:
            raw_score = entry["score"]
            try:
                claimed = float(raw_score)
            except (TypeError, ValueError):
                return Verdict(
                    verified=False,
                    confidence="low",
                    reason=f"evidence.attempts entry {raw!r} score={raw_score!r} is not a number",
                )
            if abs(claimed - attempt.score) > _SCORE_TOLERANCE:
                return Verdict(
                    verified=False,
                    confidence="low",
                    reason=(
                        f"evidence.attempts entry {raw!r} score={claimed} does not match "
                        f"attempt score {attempt.score}"
                    ),
                )

    if any_unresolvable:
        return _unverifiable(
            "one or more evidence.attempts entries is absent, unscored, unresolvable/ambiguous, "
            "or not real budget"
        )

    status = str(meta.get("status", "") or "").strip().lower()
    if status == "refuted":
        return Verdict(
            verified=True,
            confidence="low",
            reason="evidence matches attempts; note self-declared refuted",
        )

    return Verdict(verified=True, confidence="high", reason="evidence matches attempts")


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

    ``representative`` is the best member to serve in the index;
    ``see_also`` are the rest, most-relevant first (same ordering rule as
    representative selection). ``recency`` is the representative's sort
    datetime (frontmatter date, mtime fallback — see
    ``coral.hub.notes._sort_key``), cached so :func:`rank_groups` and
    :func:`render_index` don't need to re-stat/re-parse the file.
    """

    representative: Path
    see_also: list[Path]
    recency: datetime


def _tag_set(meta: dict[str, Any]) -> set[str]:
    tags = meta.get("tags")
    if isinstance(tags, list):
        return {str(t).strip() for t in tags if str(t).strip()}
    if tags:
        return {s.strip() for s in str(tags).split(",") if s.strip()}
    return set()


def _cited_attempt_keys(
    meta: dict[str, Any], coral_dir: str | Path | None, island_id: str | int | None
) -> frozenset[str]:
    """The set Rule 1 compares under set intersection: the single
    ``evidence.attempt`` (if any) unioned with every ``evidence.attempts[].attempt``
    (if the list evidence shape is used) — each resolved to the full commit
    hash when possible, else falling back to the raw cited string (same
    resolve-or-raw-string behavior as before, just unioned over every
    citation the note carries instead of a single value). A note citing a
    single attempt still yields a size-1 set — the special case that keeps
    Rule 1 grouping behavior unchanged for existing (single-attempt) notes.
    """
    evidence = meta.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}

    def _resolve_or_raw(raw: Any) -> str | None:
        raw = str(raw).strip() if raw else ""
        if not raw:
            return None
        if coral_dir is not None:
            resolved = _resolve_attempt_hash(coral_dir, raw, island_id)
            if resolved is not None:
                return resolved
        return raw

    keys: set[str] = set()

    single = _resolve_or_raw(evidence.get("attempt"))
    if single is not None:
        keys.add(single)

    attempts_list = evidence.get("attempts")
    if isinstance(attempts_list, list):
        for entry in attempts_list:
            if not isinstance(entry, dict):
                continue
            resolved = _resolve_or_raw(entry.get("attempt"))
            if resolved is not None:
                keys.add(resolved)

    return frozenset(keys)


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
      - Rule 1: their cited-attempt sets intersect (see :func:`_cited_attempt_keys`
        — each note's set is the resolved full commit hash, else the raw cited
        string, for every attempt it cites: the single ``evidence.attempt``
        plus every ``evidence.attempts[].attempt``). A note citing a single
        attempt yields a size-1 set, so two such notes still only merge on
        exact equality — the pre-existing single-attempt behavior is the
        size-1 special case of this same rule, unchanged. A multi-attempt
        (consolidated) note's larger set merges with any note that cites
        *any one* of the same attempts.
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

    attempt_keys = [_cited_attempt_keys(m, coral_dir, island_id) for m in metas]
    tag_sets = [_tag_set(m) for m in metas]

    for i in range(n):
        for j in range(i + 1, n):
            if attempt_keys[i] & attempt_keys[j]:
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
        # Representative-selection order: True > "unverifiable" > False.
        verified = verdict_map[paths[i]].verified if paths[i] in verdict_map else "unverifiable"
        rank = 0 if verified is True else 1 if verified == "unverifiable" else 2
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


# --------------------------------------------------------------------------- #
# Harvest + serve: agent view <-> shared state                                #
# --------------------------------------------------------------------------- #
#
# When the publication gate is on, notes/ and skills/ in an agent worktree are
# real directories the manager GENERATES (not symlinks). Agents write freely
# into them; the manager harvests their writes into shared state, verifies/
# stamps, then regenerates each view. A per-agent manifest records what the
# framework last wrote so agent writes are never clobbered.
#
# The notes side of this only ever touches USER notes (``coral.hub.notes.
# _is_user_note``): housekeeping/system entries -- ``notes.md``, any
# ``_``-prefixed aggregate file (e.g. ``_connections.md``,
# ``_open-questions.md``), and anything under a top-level ``raw/`` dir --
# are never harvested, never mirrored into a view, and never pruned/stamped.
# Under the gate those files are seeded as per-file symlinks into shared
# state at worktree setup time (``coral.workspace.worktree.
# setup_shared_state``), so every agent's copy already *is* the one shared
# file -- exactly the old whole-directory-symlink semantics for that
# subset, sidestepping the last-writer-wins collision a harvested real copy
# would otherwise cause.
#
# Pass order (every call site follows this, and the functions below are
# designed so calling them in this order is the natural thing to do):
#
#   1. harvest_drafts() / harvest_skills() - fold agent writes sitting in the
#      view into shared state, using the manifest from the *previous* pass to
#      tell an agent draft from a framework-written file. PERSIST the result
#      (see below) before step 4.
#   2. stamp_verdicts()                    - verify_note() + write verdicts
#      into the now-current shared notes.
#   3. group_notes() / rank_groups()       - cluster + order the (now
#      harvested + stamped) shared notes.
#   4. generate_notes_view() /
#      generate_skills_view()              - rebuild the view from shared
#      state and save the new manifest for next pass.
#
# Harvest must always run before regenerate: regenerate treats shared state
# as ground truth and overwrites the view from it, so any agent edit still
# sitting only in the view would be lost if harvest hadn't already folded it
# into shared state first.
#
# Manifest handoff between steps 1 and 4 (Bug 3 fix): harvest_drafts() /
# harvest_skills() mutate the ``manifest`` dict they're given IN PLACE,
# recording the hash of every file they just reconciled with shared state
# (copied, or found already identical there) -- see _harvest_from_view()'s
# docstring. Step 4's regenerate (via _mirror_into_view()) needs to see
# that exact hash as its "previous pass" baseline to recognize the view
# copy as framework-owned-and-unmodified and safely overwrite it with the
# (possibly just-stamped, step 2) target content. But _mirror_into_view()
# always does its OWN load_manifest() call rather than accepting a
# pre-loaded dict -- so if steps 1 and 4 are two different calls (as the
# notes side is: harvest_drafts() in AgentManager._do_publication_pass()'s
# step 1, generate_notes_view() in its step 4) or even just two calls
# inside the same function (as generate_skills_view() below), the harvest
# step's in-memory mutation MUST be persisted via save_manifest() before
# the regenerate step's load_manifest() call runs, or it's invisible.
# Every call site that harvests must therefore call save_manifest() right
# after harvest, before regenerate: AgentManager._do_publication_pass()
# does so explicitly between its steps 1 and 4; generate_skills_view()
# does so internally between its own harvest and mirror calls. Skipping
# this turns every stamped note into a permanent false "still an unsynced
# agent draft", which gets re-harvested (silently wiping the stamp) and
# re-stamped every single tick forever -- the pass never settles.

_MANIFEST_DIR = ".publication"


def _manifest_path(public_root: str | Path, agent_id: str, *, kind: str = "notes") -> Path:
    suffix = "" if kind == "notes" else f".{kind}"
    return Path(public_root) / _MANIFEST_DIR / f"{agent_id}{suffix}.json"


def load_manifest(public_root: str | Path, agent_id: str, *, kind: str = "notes") -> dict[str, str]:
    """Load the per-agent harvest/serve manifest.

    Maps view-relative POSIX path -> sha256 of the file content the
    framework last wrote there. A missing manifest file (never written yet)
    returns an empty dict — the first pass then treats every file currently
    in the view as a potential agent draft (see :func:`harvest_drafts`),
    which is exactly right on migration from the old symlink-based view: the
    dir may already contain pre-existing shared content, and harvesting a
    file that's already byte-identical in shared state is a no-op.
    """
    path = _manifest_path(public_root, agent_id, kind=kind)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def save_manifest(
    public_root: str | Path, agent_id: str, manifest: dict[str, str], *, kind: str = "notes"
) -> None:
    """Save the per-agent manifest atomically (tmp file + ``os.replace``, same
    dir). Skipped entirely when the content on disk already matches, so an
    unchanged pass leaves the manifest file's mtime untouched too."""
    path = _manifest_path(public_root, agent_id, kind=kind)
    payload = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    _write_if_changed(path, payload.encode("utf-8"))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically: tmp file in the same directory,
    then ``os.replace`` — same pattern as ``notes.upsert_frontmatter`` and
    ``attempts._write_attempt_json``. Required (not a directory swap) so
    Docker bind mounts always see the new content.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _write_if_changed(path: Path, data: bytes) -> bool:
    """Write ``data`` to ``path`` (atomically) only if it differs from what's
    already there. Returns whether a write happened. Comparing by sha256
    (rather than always writing) is what keeps an unchanged regenerate pass
    from touching any mtimes or leaving tmp-file churn.
    """
    if path.exists():
        try:
            if _sha256_bytes(path.read_bytes()) == _sha256_bytes(data):
                return False
        except OSError:
            pass
    _atomic_write_bytes(path, data)
    return True


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


# See-also stub: the framework appends this to a group representative's
# *served view copy only* — shared notes (the canonical source) never carry
# it. Delimited by exact marker lines so it can be stripped deterministically
# before an edited representative is harvested back into shared state.
_SEE_ALSO_START = "<!-- coral:see-also -->"
_SEE_ALSO_END = "<!-- /coral:see-also -->"

_SEE_ALSO_RE = re.compile(
    r"\n*" + re.escape(_SEE_ALSO_START) + r".*?" + re.escape(_SEE_ALSO_END) + r"\n*",
    re.DOTALL,
)


def _render_see_also_block(links: list[tuple[str, str]]) -> str:
    lines = [_SEE_ALSO_START]
    lines += [f"- see also: [{title}]({link})" for title, link in links]
    lines.append(_SEE_ALSO_END)
    return "\n".join(lines)


def _append_see_also_stub(content: str, links: list[tuple[str, str]]) -> str:
    """Append the see-also stub to a shared note's text for the view copy.

    ``content`` is assumed to already end in a trailing newline (as note
    files do); the stub is appended with exactly one blank line of
    separation so :func:`strip_see_also_stub` can undo this exactly when
    nothing else about the file changed.
    """
    return content.rstrip("\n") + "\n\n" + _render_see_also_block(links) + "\n"


def strip_see_also_stub(content: str) -> str:
    """Remove the framework-appended see-also stub (see
    :func:`_append_see_also_stub`) from ``content``, if present.

    A no-op on content that never had one. Used by :func:`harvest_drafts` so
    the stub — which only belongs in the served view copy of a group
    representative — never leaks into the shared, canonical copy of the
    note when that file is harvested.
    """
    return _SEE_ALSO_RE.sub("\n", content)


def _harvest_from_view(
    view_dir: str | Path,
    shared_dir: str | Path,
    manifest: dict[str, str],
    *,
    glob: str,
    exclude: Callable[[Path], bool] = lambda _p: False,
    transform: Callable[[bytes], bytes] | None = None,
) -> list[str]:
    """Copy agent-authored/modified files from a view into shared state.

    Core walker shared by :func:`harvest_drafts` and :func:`harvest_skills`.
    Walks ``view_dir`` recursively for files matching ``glob``, skipping
    any ``exclude`` flags. A file is an *agent draft* — copied into
    ``shared_dir`` — when its current sha256 is absent from or differs
    from ``manifest`` (view-relative POSIX path -> sha256 the framework
    last wrote there); a hash match means framework-owned and unmodified
    this pass, skipped entirely. ``transform``, if given, runs on a
    draft's raw bytes before the write (:func:`harvest_drafts` uses it to
    strip the see-also stub). A transformed draft already byte-identical
    to what's in ``shared_dir`` is a no-op — this is what makes harvesting
    a view that started as a plain copy of shared state a no-op too.

    Mutates ``manifest`` IN PLACE (Bug 3 fix): every file inspected here
    that ends up content-reconciled with ``shared_dir`` this call — both a
    file actually copied AND a file skipped because ``shared_dir`` already
    holds identical (post-transform) content — gets ``manifest[rel]`` set
    to ``current_hash``, the sha256 of the view file's raw, PRE-transform,
    current on-disk bytes. That's the exact value a same-pass
    :func:`_mirror_into_view` call needs as ``prev_hash`` to recognize this
    file as framework-owned-and-unmodified-since-harvest and legitimately
    overwrite it with the (possibly just-stamped) target content. Without
    this, the view copy would look like it diverged from every candidate
    hash (data changed underneath it between harvest and mirror, from this
    same pass's stamping) and would be left alone forever — and the next
    pass's harvest, still seeing no manifest entry, would re-harvest the
    untouched, now-stale view copy right back over shared state, silently
    wiping whatever verify/stamp just wrote and looping forever. A file
    skipped because it already matched ``manifest`` (framework-owned,
    genuinely unmodified) is left alone — its entry is already correct.
    An unreadable file (``current_hash is None``) is skipped without being
    recorded.

    This mutation is only visible to callers holding a reference to the
    same ``manifest`` object in memory. A caller whose next read of this
    agent's manifest goes through a *separate* :func:`load_manifest` call
    (rather than reusing this same dict) must persist the mutation first
    via :func:`save_manifest` — see :func:`generate_skills_view` and
    ``AgentManager._do_publication_pass`` for the two call sites that do,
    and the module docstring's pass-order note above for why.

    Returns the view-relative POSIX paths actually written.
    """
    view_dir = Path(view_dir)
    shared_dir = Path(shared_dir)
    harvested: list[str] = []
    if not view_dir.is_dir():
        return harvested

    for path in sorted(p for p in view_dir.rglob(glob) if p.is_file() and not exclude(p)):
        rel = path.relative_to(view_dir).as_posix()
        current_hash = _sha256_file(path)
        if current_hash is None:
            continue  # unreadable
        if manifest.get(rel) == current_hash:
            continue  # framework-owned and unmodified -- manifest entry already correct

        try:
            data = path.read_bytes()
        except OSError:
            continue
        if transform is not None:
            data = transform(data)
        dest = shared_dir / rel
        if dest.exists() and _sha256_file(dest) == _sha256_bytes(data):
            manifest[rel] = current_hash  # already identical in shared -> reconciled, no write needed
            continue

        _atomic_write_bytes(dest, data)
        manifest[rel] = current_hash
        harvested.append(rel)

    return harvested


def harvest_drafts(
    view_dir: str | Path, shared_notes_dir: str | Path, manifest: dict[str, str]
) -> list[str]:
    """Copy agent-authored/modified notes from the view into shared state.

    :func:`_harvest_from_view` wrapper: ``*.md`` only, and only *user* notes
    (:func:`coral.hub.notes._is_user_note`, evaluated relative to
    ``view_dir`` since the view mirrors ``shared_notes_dir``'s structure
    file-for-file) -- this excludes ``index.md`` (generated, see
    :func:`render_index`) along with every other housekeeping entry
    (``notes.md``, ``_``-prefixed aggregates, top-level ``raw/``). Those are
    seeded as per-file symlinks into shared state at worktree setup time
    (``coral.workspace.worktree.setup_shared_state``), so an agent's edit to
    one is already a write to the shared file directly -- harvesting it here
    too would collide two agents' real copies via last-writer-wins. The
    framework-appended see-also stub is stripped from a draft's content
    before it's compared/written (see :func:`strip_see_also_stub`).

    Mutates ``manifest`` in place with every reconciled file's hash -- see
    :func:`_harvest_from_view`'s docstring for the exact contract and why
    it matters. The caller (``AgentManager._do_publication_pass``) persists
    it via :func:`save_manifest` right after this call.
    """

    def _strip(data: bytes) -> bytes:
        return strip_see_also_stub(data.decode("utf-8")).encode("utf-8")

    view_dir = Path(view_dir)
    return _harvest_from_view(
        view_dir,
        shared_notes_dir,
        manifest,
        glob="*.md",
        exclude=lambda p: not _is_user_note(p, view_dir),
        transform=_strip,
    )


def _coral_verified_value(verified: bool | Literal["unverifiable"]) -> bool | None:
    """Map :attr:`Verdict.verified` onto the frontmatter value :func:`stamp_verdicts`
    writes for ``coral_verified``.

    True/False stamp literally. ``"unverifiable"`` stamps ``None`` (YAML
    ``null``) — never the literal string ``"unverifiable"``: that string is
    truthy, and ``notes._publication_status_token`` treats any *present*
    ``coral_verified`` as a real verdict (``"verified"`` if truthy, else
    ``"refuted"``), so writing the string would render an unverifiable note
    as ``[verified/...]``.

    ``notes._parse_note_file`` drops ``None``-valued trace fields when
    building the entry dict ``list_notes()``/``format_notes_list()`` read
    (``val not in (None, "", [], {})``), so a ``coral_verified: null`` is
    indistinguishable from an absent ``coral_verified`` to the renderer —
    exactly the ``[unverified]`` contract (``coral_verified`` absent,
    ``coral_confidence`` present). ``upsert_frontmatter`` can only overwrite
    a scalar value, not delete a key, so writing ``null`` is also how a
    *stale* ``coral_verified: true``/``false`` left over from an earlier
    pass gets cleared when a note's verdict later becomes unverifiable —
    without needing a key-removal capability.
    """
    return None if verified == "unverifiable" else verified


def stamp_verdicts(
    shared_notes_dir: str | Path,
    verdicts: dict[Path, Verdict],
    *,
    now: datetime | None = None,
) -> list[Path]:
    """Stamp :func:`verify_note` verdicts into shared source notes' frontmatter.

    For each ``(note_path, verdict)`` pair (``note_path`` may be absolute, or
    relative to ``shared_notes_dir`` — both resolve to the same file), maps
    the :class:`Verdict` onto ``coral_verified`` (see
    :func:`_coral_verified_value`) / ``coral_confidence`` / ``coral_reason``
    and upserts it via ``notes.upsert_frontmatter`` — but ONLY when at least
    one of those three values actually differs from what the note's
    frontmatter already carries. ``upsert_frontmatter`` on its own is
    idempotent for a byte-identical rewrite, but it would still stamp a
    fresh ``coral_checked_at`` on every call; gating on an actual value
    change is what keeps an unchanged note's ``coral_checked_at`` from
    drifting forward on every pass.

    Returns the paths actually rewritten.
    """
    shared_notes_dir = Path(shared_notes_dir)
    now = now or datetime.now(UTC)
    checked_at = now.isoformat()

    changed: list[Path] = []
    for raw_path, verdict in verdicts.items():
        path = Path(raw_path)
        if not path.is_absolute():
            path = shared_notes_dir / path
        if not path.is_file():
            continue
        try:
            text = path.read_text()
        except OSError:
            continue
        meta, _ = _parse_frontmatter(text)
        if not meta:
            continue

        new_values = {
            "coral_verified": _coral_verified_value(verdict.verified),
            "coral_confidence": verdict.confidence,
            "coral_reason": verdict.reason,
        }
        if all(meta.get(key) == value for key, value in new_values.items()):
            continue  # nothing actually changed -> leave coral_checked_at alone too

        new_values["coral_checked_at"] = checked_at
        if upsert_frontmatter(path, new_values):
            changed.append(path)
    return changed


def _mirror_into_view(
    view_dir: str | Path,
    files: dict[str, bytes],
    public_root: str | Path,
    agent_id: str,
    *,
    kind: str,
    unconditional: dict[str, bytes] | None = None,
) -> None:
    """Write ``files`` into ``view_dir`` and save the updated manifest.

    Core shared by :func:`generate_notes_view` and
    :func:`generate_skills_view`: both assemble ``files`` (view-relative
    POSIX path -> content bytes, mirroring shared state) and hand the
    write/guard/prune/manifest mechanics off to this function.

    Every write goes through :func:`_write_if_changed` — tmp file +
    ``os.replace`` in ``view_dir`` itself, never a directory swap (Docker
    bind mounts don't see those) — skipped when the sha256 already
    matches, so an unchanged pass touches no mtimes.

    Three-way clobber-window guard, ``files`` only (``unconditional``
    bypasses it — see below): a view copy is overwritten only when it's
    absent, or its *current* on-disk sha256 equals either (a) the
    manifest's previous-pass hash (framework-owned, unedited since) or (b)
    the target hash about to be written (already in sync, e.g. this pass's
    harvest just folded that edit into shared state). Otherwise the file
    diverged from both — an agent edit landed in the window between
    harvest and this call — and it's left untouched, its *previous*
    manifest entry carried forward (or omitted, if none) rather than
    overwritten with the hash of content we didn't actually write. That
    carried-forward/absent entry is what makes the edit look like a draft
    again next pass, so :func:`harvest_drafts`/:func:`harvest_skills` picks
    it up instead of it being silently lost.

    ``unconditional`` entries (the notes view's generated ``index.md``)
    skip the guard — always written, always recorded — since their content
    is wholly framework-owned and a view-side edit to them is meant to be
    discarded, not treated as a draft.

    A previous-manifest entry no longer in this pass's combined set
    (``files`` + ``unconditional``) is deleted from the view, but only if
    its on-disk sha256 still equals the manifest's recorded hash (unedited
    since); an edited stale file is left alone as an ordinary draft, picked
    up by the next pass's harvest.

    Saves the agent's ``kind`` manifest (see :func:`load_manifest` /
    :func:`save_manifest`) to exactly what was written/kept this pass.
    """
    view_dir = Path(view_dir)
    manifest = load_manifest(public_root, agent_id, kind=kind)

    new_manifest: dict[str, str] = {}
    for rel, content_bytes in files.items():
        dest = view_dir / rel
        prev_hash = manifest.get(rel)
        target_hash = _sha256_bytes(content_bytes)
        current_hash = _sha256_file(dest) if dest.exists() else None
        if current_hash is None or current_hash in (prev_hash, target_hash):
            _write_if_changed(dest, content_bytes)
            new_manifest[rel] = target_hash
        elif prev_hash is not None:
            new_manifest[rel] = prev_hash
        # else: leave rel out of new_manifest entirely -- an edited/foreign
        # file with no prior tracked hash stays a draft candidate every pass
        # until harvest picks it up.

    for rel, content_bytes in (unconditional or {}).items():
        _write_if_changed(view_dir / rel, content_bytes)
        new_manifest[rel] = _sha256_bytes(content_bytes)

    for rel, old_hash in manifest.items():
        if rel in new_manifest:
            continue
        stale = view_dir / rel
        if stale.is_file() and _sha256_file(stale) == old_hash:
            try:
                stale.unlink()
            except OSError:
                pass

    save_manifest(public_root, agent_id, new_manifest, kind=kind)


def generate_notes_view(
    view_dir: str | Path,
    shared_notes_dir: str | Path,
    public_root: str | Path,
    agent_id: str,
    verdicts: dict[Path, Verdict],
    ranked_groups: list[Group],
) -> None:
    """Regenerate one agent's served notes view from shared state.

    Call only after harvest_drafts() -> stamp_verdicts() ->
    group_notes()/rank_groups() this pass (see the module-level pass-order
    note above); ``verdicts``/``ranked_groups`` are their output, and
    ``shared_notes_dir`` is treated as ground truth.

    Assembles a verbatim-copy content map of every *user note*
    (:func:`coral.hub.notes._is_user_note`, via :func:`_iter_user_note_files`)
    under ``shared_notes_dir`` — except a group representative, which gets
    the see-also stub appended (see :func:`strip_see_also_stub`), linking
    its group's other members by path relative to ``view_dir`` — plus the
    generated ``index.md`` (:func:`render_index`, in ``ranked_groups``
    order — call :func:`rank_groups` first), passed through as
    :func:`_mirror_into_view`'s ``unconditional`` entry. Housekeeping
    entries (``notes.md``, ``_``-prefixed aggregates, top-level ``raw/``)
    are excluded from this mirrored set entirely — never written here,
    never pruned, never see-also-stubbed. They're served instead via the
    per-file symlinks into shared state that ``coral.workspace.worktree.
    setup_shared_state`` seeds at worktree setup time, so every agent's
    view already *is* the one shared file for those. See that function's
    docstring for the write/guard/prune/manifest contract.
    """
    view_dir = Path(view_dir)
    shared_notes_dir = Path(shared_notes_dir)
    view_dir.mkdir(parents=True, exist_ok=True)

    # See-also links, keyed by the representative's path relative to
    # shared_notes_dir. Values relative to shared_notes_dir equal the
    # equivalent path relative to view_dir (the view mirrors shared state
    # file-for-file), so no cross-directory relpath math is needed.
    rep_links: dict[str, list[tuple[str, str]]] = {}
    for group in ranked_groups:
        if not group.see_also:
            continue
        try:
            rep_rel = group.representative.relative_to(shared_notes_dir).as_posix()
        except ValueError:
            continue
        links: list[tuple[str, str]] = []
        for member in group.see_also:
            try:
                member_rel = member.relative_to(shared_notes_dir).as_posix()
            except ValueError:
                continue
            title = _read_note_for_index(member).get("title") or member.stem
            links.append((title, member_rel))
        if links:
            rep_links[rep_rel] = links

    files: dict[str, bytes] = {}
    for src in _iter_user_note_files(shared_notes_dir):
        rel = src.relative_to(shared_notes_dir).as_posix()
        try:
            content = src.read_text()
        except OSError:
            continue
        links = rep_links.get(rel)
        if links:
            content = _append_see_also_stub(content, links)
        files[rel] = content.encode("utf-8")

    # base_dir=shared_notes_dir (not view_dir): the view mirrors
    # shared_notes_dir's relative structure file-for-file, so the two
    # produce identical relative-link strings, and this avoids re-keying the
    # (shared-rooted) verdicts dict and ranked_groups paths.
    index_bytes = render_index(ranked_groups, verdicts, base_dir=shared_notes_dir).encode("utf-8")

    _mirror_into_view(
        view_dir, files, public_root, agent_id, kind="notes", unconditional={"index.md": index_bytes}
    )


def harvest_skills(
    view_skills_dir: str | Path, shared_skills_dir: str | Path, manifest: dict[str, str]
) -> list[str]:
    """Copy agent-written/changed skill files from the view into shared skills.

    :func:`_harvest_from_view` wrapper: every file, recursively, no
    exclusion or transform — neither ``index.md`` nor the see-also stub
    concept applies to skills.

    Mutates ``manifest`` in place with every reconciled file's hash -- see
    :func:`_harvest_from_view`'s docstring for the exact contract and why
    it matters. :func:`generate_skills_view` (the only caller) persists it
    via :func:`save_manifest` right after this call, before its own
    :func:`_mirror_into_view` call reloads it.
    """
    return _harvest_from_view(view_skills_dir, shared_skills_dir, manifest, glob="*")


def generate_skills_view(
    view_skills_dir: str | Path,
    shared_skills_dir: str | Path,
    public_root: str | Path,
    agent_id: str,
) -> list[str]:
    """Harvest + mirror one agent's served skills view against shared skills.

    No verify/group/rank/index for skills, so — unlike notes — harvest and
    regenerate are one call: :func:`harvest_skills` first (the ``"skills"``
    manifest), then :func:`_mirror_into_view` mirrors ``shared_skills_dir``
    back into ``view_skills_dir`` verbatim (every file, no ``unconditional``
    entry).

    ``harvest_skills`` mutates its ``manifest`` dict in place with what it
    reconciled (see its docstring / Bug 3 fix), but ``_mirror_into_view``
    reloads the manifest itself via its own :func:`load_manifest` call
    rather than reusing this in-memory dict -- so the mutation is persisted
    via :func:`save_manifest` here, between the two calls, or it would be
    invisible to the mirror step and this pass's harvested/reconciled files
    would look unsynced forever (see the module docstring's pass-order note).

    Returns the view-relative POSIX paths harvested into shared state.
    """
    view_skills_dir = Path(view_skills_dir)
    shared_skills_dir = Path(shared_skills_dir)
    view_skills_dir.mkdir(parents=True, exist_ok=True)
    shared_skills_dir.mkdir(parents=True, exist_ok=True)

    manifest = load_manifest(public_root, agent_id, kind="skills")
    harvested = harvest_skills(view_skills_dir, shared_skills_dir, manifest)
    save_manifest(public_root, agent_id, manifest, kind="skills")

    files: dict[str, bytes] = {}
    for src in sorted(p for p in shared_skills_dir.rglob("*") if p.is_file()):
        rel = src.relative_to(shared_skills_dir).as_posix()
        try:
            files[rel] = src.read_bytes()
        except OSError:
            continue

    _mirror_into_view(view_skills_dir, files, public_root, agent_id, kind="skills")
    return harvested
