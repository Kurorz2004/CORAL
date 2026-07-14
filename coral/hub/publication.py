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
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from coral.hub.attempts import _attempts_dir, read_attempt
from coral.hub.notes import (
    UNATTRIBUTED_CREATOR,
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
# Pass order (every call site follows this, and the functions below are
# designed so calling them in this order is the natural thing to do):
#
#   1. harvest_drafts() / harvest_skills() - fold agent writes sitting in the
#      view into shared state, using the manifest from the *previous* pass to
#      tell an agent draft from a framework-written file.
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


def harvest_drafts(
    view_dir: str | Path, shared_notes_dir: str | Path, manifest: dict[str, str]
) -> list[str]:
    """Copy agent-authored/modified notes from the view into shared state.

    Walks ``view_dir`` recursively for ``*.md`` files. A file is an *agent
    draft* when its current sha256 is absent from, or differs from,
    ``manifest`` (view-relative POSIX path -> sha256 the framework last
    wrote there) — i.e. it's new, or the agent edited it since the
    framework last wrote it. A file whose current hash matches its manifest
    entry is framework-owned and untouched this pass — skipped entirely.

    ``index.md`` is excluded unconditionally, anywhere it's found: it's a
    generated file, and any agent edits to it are discarded (the next
    regenerate pass overwrites it from :func:`render_index`).

    Before copying a draft, the framework-appended see-also stub is
    stripped (see :func:`strip_see_also_stub`) — shared notes never carry
    it, even for a harvested copy of a group representative. If the
    resulting content is already byte-identical to what's in
    ``shared_notes_dir`` at that path, the write is skipped (this is what
    makes harvesting a view that started as a plain copy of shared state —
    the post-symlink-migration case — a no-op).

    Returns the view-relative POSIX paths that were actually written into
    ``shared_notes_dir`` this call.
    """
    view_dir = Path(view_dir)
    shared_notes_dir = Path(shared_notes_dir)
    harvested: list[str] = []
    if not view_dir.is_dir():
        return harvested

    for path in sorted(view_dir.rglob("*.md")):
        if not path.is_file() or path.name == "index.md":
            continue
        rel = path.relative_to(view_dir).as_posix()
        current_hash = _sha256_file(path)
        if current_hash is None or manifest.get(rel) == current_hash:
            continue  # framework-owned and unmodified, or unreadable

        try:
            text = path.read_text()
        except OSError:
            continue
        stripped = strip_see_also_stub(text)
        dest_bytes = stripped.encode("utf-8")
        dest = shared_notes_dir / rel
        if dest.exists() and _sha256_file(dest) == _sha256_bytes(dest_bytes):
            continue  # already identical in shared -> no-op

        _atomic_write_bytes(dest, dest_bytes)
        harvested.append(rel)

    return harvested


_VERDICT_FRONTMATTER_FIELDS = ("coral_verified", "coral_confidence", "coral_reason")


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


def generate_notes_view(
    view_dir: str | Path,
    shared_notes_dir: str | Path,
    public_root: str | Path,
    agent_id: str,
    verdicts: dict[Path, Verdict],
    ranked_groups: list[Group],
) -> None:
    """Regenerate one agent's served notes view from shared state.

    Call this only after harvest_drafts() -> stamp_verdicts() ->
    group_notes()/rank_groups() have already run this pass against
    ``shared_notes_dir`` (see the module-level pass-order note above) —
    ``verdicts``/``ranked_groups`` are their output, and this function
    treats ``shared_notes_dir`` as ground truth.

    Writes, for every ``*.md`` file under ``shared_notes_dir``: a verbatim
    copy at the same relative path under ``view_dir`` — except a group
    representative (``group.representative`` for each group in
    ``ranked_groups``), which additionally gets the see-also stub appended
    (see :func:`strip_see_also_stub`), linking its group's other members by
    path relative to ``view_dir``. Also writes ``view_dir/index.md`` via
    :func:`render_index`, in ``ranked_groups`` order (call
    :func:`rank_groups` first).

    Every write goes through :func:`_write_if_changed` — tmp file +
    ``os.replace`` in ``view_dir`` itself (never a directory swap — Docker
    bind mounts don't see those), and skipped entirely when the sha256
    already matches what's on disk, so an unchanged pass touches no mtimes.

    Clobber-window guard: a view copy is only overwritten when it's absent,
    or its *current* on-disk sha256 equals either (a) the manifest's
    recorded hash from the *previous* pass (framework-owned, unedited since
    then) or (b) the sha256 of the content about to be written (already in
    sync — e.g. this same pass's ``harvest_drafts()`` just folded that exact
    edit into ``shared_notes_dir``, so writing it back is a safe no-op).
    Otherwise the view file diverged from both what we last wrote *and* what
    we're about to write — an agent edit landed in the window between
    harvest and this call — and it's left untouched, with its *previous*
    manifest entry carried forward unchanged (or omitted, if it never had
    one) instead of being overwritten with the hash of content we didn't
    actually write. That's what makes the edit visible as a draft again
    (mismatched against the carried-forward/absent manifest entry) and
    harvested by the *next* pass's :func:`harvest_drafts`, rather than
    silently destroyed and its loss masked by a manifest that claims the
    framework wrote what's now on disk.

    Files present in the agent's *notes* manifest (framework-generated last
    pass) that are no longer part of this pass's generated set are deleted
    from the view — but only when their current on-disk sha256 still equals
    the manifest's recorded hash (the agent hasn't edited them since). An
    agent-edited stale file is left alone; it becomes an ordinary agent
    draft and is picked up by the next pass's :func:`harvest_drafts` instead
    of being silently deleted.

    Updates the agent's notes manifest to exactly the set of files
    written/kept this pass (keyed by view-relative POSIX path) and saves it
    atomically (see :func:`load_manifest`/:func:`save_manifest`).
    """
    view_dir = Path(view_dir)
    shared_notes_dir = Path(shared_notes_dir)
    public_root = Path(public_root)
    view_dir.mkdir(parents=True, exist_ok=True)

    manifest = load_manifest(public_root, agent_id, kind="notes")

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

    new_manifest: dict[str, str] = {}
    if shared_notes_dir.is_dir():
        for src in sorted(shared_notes_dir.rglob("*.md")):
            if not src.is_file():
                continue
            rel = src.relative_to(shared_notes_dir).as_posix()
            try:
                content = src.read_text()
            except OSError:
                continue
            links = rep_links.get(rel)
            if links:
                content = _append_see_also_stub(content, links)
            content_bytes = content.encode("utf-8")

            dest = view_dir / rel
            prev_hash = manifest.get(rel)
            target_hash = _sha256_bytes(content_bytes)
            current_hash = _sha256_file(dest) if dest.exists() else None
            if current_hash is None or current_hash in (prev_hash, target_hash):
                _write_if_changed(dest, content_bytes)
                new_manifest[rel] = target_hash
            elif prev_hash is not None:
                new_manifest[rel] = prev_hash
            # else: leave rel out of new_manifest entirely -- an edited/
            # foreign file with no prior tracked hash stays a draft
            # candidate every pass until harvest_drafts() picks it up.

    # base_dir=shared_notes_dir (not view_dir): the view mirrors
    # shared_notes_dir's relative structure file-for-file, so the two
    # produce identical relative-link strings, and this avoids re-keying the
    # (shared-rooted) verdicts dict and ranked_groups paths.
    index_text = render_index(ranked_groups, verdicts, base_dir=shared_notes_dir)
    index_bytes = index_text.encode("utf-8")
    _write_if_changed(view_dir / "index.md", index_bytes)
    new_manifest["index.md"] = _sha256_bytes(index_bytes)

    for rel, old_hash in manifest.items():
        if rel in new_manifest:
            continue
        stale = view_dir / rel
        if stale.is_file() and _sha256_file(stale) == old_hash:
            try:
                stale.unlink()
            except OSError:
                pass

    save_manifest(public_root, agent_id, new_manifest, kind="notes")


def harvest_skills(
    view_skills_dir: str | Path, shared_skills_dir: str | Path, manifest: dict[str, str]
) -> list[str]:
    """Copy agent-written/changed skill files from the view into shared skills.

    Skills are directories containing files (SKILL.md plus arbitrary
    supporting files), so unlike :func:`harvest_drafts` this walks every
    file recursively — not just ``*.md`` — and there is no ``index.md``
    exclusion or see-also stripping (neither concept applies to skills).
    Otherwise identical mechanics: a file whose current sha256 is absent
    from or differs from ``manifest`` is an agent draft, copied atomically;
    a draft that's already byte-identical in shared state is a no-op.

    Returns the view-relative POSIX paths actually written into
    ``shared_skills_dir`` this call.
    """
    view_skills_dir = Path(view_skills_dir)
    shared_skills_dir = Path(shared_skills_dir)
    harvested: list[str] = []
    if not view_skills_dir.is_dir():
        return harvested

    for path in sorted(p for p in view_skills_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(view_skills_dir).as_posix()
        current_hash = _sha256_file(path)
        if current_hash is None or manifest.get(rel) == current_hash:
            continue

        try:
            data = path.read_bytes()
        except OSError:
            continue
        dest = shared_skills_dir / rel
        if dest.exists() and _sha256_file(dest) == _sha256_bytes(data):
            continue

        _atomic_write_bytes(dest, data)
        harvested.append(rel)

    return harvested


def generate_skills_view(
    view_skills_dir: str | Path,
    shared_skills_dir: str | Path,
    public_root: str | Path,
    agent_id: str,
) -> list[str]:
    """Harvest + mirror one agent's served skills view against shared skills.

    No verify/group/rank/index for skills, so — unlike notes — harvest and
    regenerate are one call: first harvests agent-written/changed files from
    ``view_skills_dir`` into ``shared_skills_dir`` (see
    :func:`harvest_skills`, using the ``"skills"`` manifest), then mirrors
    ``shared_skills_dir`` back into ``view_skills_dir`` verbatim (every file,
    any type, recursively) via the same atomic writer, the same
    clobber-window guard, and the same prune rule as
    :func:`generate_notes_view` (a stale/diverged view file is left
    untouched — never overwritten or deleted — unless it's still unedited
    since the framework wrote it; see that function's docstring for the
    exact three-way rule).

    Updates and saves the agent's skills manifest. Returns the view-relative
    POSIX paths harvested from the view into shared state this call.
    """
    view_skills_dir = Path(view_skills_dir)
    shared_skills_dir = Path(shared_skills_dir)
    public_root = Path(public_root)
    view_skills_dir.mkdir(parents=True, exist_ok=True)
    shared_skills_dir.mkdir(parents=True, exist_ok=True)

    manifest = load_manifest(public_root, agent_id, kind="skills")
    harvested = harvest_skills(view_skills_dir, shared_skills_dir, manifest)

    new_manifest: dict[str, str] = {}
    for src in sorted(p for p in shared_skills_dir.rglob("*") if p.is_file()):
        rel = src.relative_to(shared_skills_dir).as_posix()
        try:
            data = src.read_bytes()
        except OSError:
            continue

        dest = view_skills_dir / rel
        prev_hash = manifest.get(rel)
        target_hash = _sha256_bytes(data)
        current_hash = _sha256_file(dest) if dest.exists() else None
        if current_hash is None or current_hash in (prev_hash, target_hash):
            _write_if_changed(dest, data)
            new_manifest[rel] = target_hash
        elif prev_hash is not None:
            new_manifest[rel] = prev_hash
        # else: leave rel out of new_manifest -- edited/foreign file with no
        # prior tracked hash stays a draft candidate until harvested.

    for rel, old_hash in manifest.items():
        if rel in new_manifest:
            continue
        stale = view_skills_dir / rel
        if stale.is_file() and _sha256_file(stale) == old_hash:
            try:
                stale.unlink()
            except OSError:
                pass

    save_manifest(public_root, agent_id, new_manifest, kind="skills")
    return harvested
