"""Tests for the publication gate (config flag + notes.py plumbing).

Task 1: ``agents.publication_gate`` config flag (default False, dotlist
override). Task 2: ``coral.hub.notes.upsert_frontmatter`` and the
``format_notes_list`` status-token suffix. This file grows as later tasks
land the gate's verification logic.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

from coral.config import AgentConfig, CoralConfig, TaskConfig
from coral.hub.attempts import write_attempt
from coral.hub.notes import _parse_frontmatter, format_notes_list, list_notes, upsert_frontmatter
from coral.hub.publication import (
    Group,
    Verdict,
    generate_notes_view,
    generate_skills_view,
    group_notes,
    harvest_drafts,
    harvest_skills,
    load_manifest,
    rank_groups,
    render_index,
    stamp_verdicts,
    verify_note,
)
from coral.types import Attempt
from coral.workspace.worktree import repoint_shared_state, setup_shared_state

# --------------------------------------------------------------------------- #
# Task 1 — config flag
# --------------------------------------------------------------------------- #


def test_publication_gate_default_false():
    config = AgentConfig()
    assert config.publication_gate is False


def test_publication_gate_dotlist_override():
    config = CoralConfig(
        task=TaskConfig(name="test", description="A test"),
        agents=AgentConfig(),
    )
    assert config.agents.publication_gate is False

    merged = CoralConfig.merge_dotlist(config, ["agents.publication_gate=true"])
    assert merged.agents.publication_gate is True
    # Original unchanged
    assert config.agents.publication_gate is False


# --------------------------------------------------------------------------- #
# Task 2 — upsert_frontmatter
# --------------------------------------------------------------------------- #


def _write_note(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_upsert_frontmatter_adds_and_updates_keys(tmp_path):
    note = tmp_path / "public" / "notes" / "note.md"
    _write_note(
        note,
        "---\n"
        "creator: agent-1\n"
        "created: 2026-03-14T00:00:00-00:00\n"
        "claim: matmul tiling helps\n"
        "---\n"
        "\n"
        "# Title\n"
        "Body text.\n",
    )

    ok = upsert_frontmatter(note, {"coral_verified": True, "coral_confidence": "high"})
    assert ok is True

    entries = list_notes(tmp_path)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["coral_verified"] is True
    assert entry["coral_confidence"] == "high"
    # Untouched fields preserved
    assert entry["creator"] == "agent-1"
    assert entry["claim"] == "matmul tiling helps"
    assert entry["body"] == "# Title\nBody text."


def test_upsert_frontmatter_preserves_body_byte_for_byte(tmp_path):
    note = tmp_path / "note.md"
    body = "# Title\n\nSome body text with\nmultiple lines.\n\n- a\n- b\n"
    _write_note(note, f"---\ncreator: agent-1\n---\n\n{body}")

    upsert_frontmatter(note, {"coral_verified": False})

    _, parsed_body = _parse_frontmatter(note.read_text())
    assert parsed_body == body.strip()


def test_upsert_frontmatter_idempotent(tmp_path):
    note = tmp_path / "note.md"
    _write_note(
        note,
        "---\ncreator: agent-1\nclaim: something\n---\n\n# Title\nBody.\n",
    )

    upsert_frontmatter(note, {"coral_verified": True, "coral_reason": "matches attempt 7b1e4d"})
    after_first = note.read_text()

    upsert_frontmatter(note, {"coral_verified": True, "coral_reason": "matches attempt 7b1e4d"})
    after_second = note.read_text()

    assert after_first == after_second


def test_upsert_frontmatter_no_frontmatter_is_noop(tmp_path):
    note = tmp_path / "note.md"
    original = "# Just a title\nNo frontmatter here.\n"
    _write_note(note, original)

    ok = upsert_frontmatter(note, {"coral_verified": True})

    assert ok is False
    assert note.read_text() == original


def test_upsert_frontmatter_atomic_no_leftover_tmp(tmp_path):
    note = tmp_path / "note.md"
    _write_note(note, "---\ncreator: agent-1\n---\n\n# Title\nBody.\n")

    upsert_frontmatter(note, {"coral_verified": True})

    leftover = [p for p in tmp_path.iterdir() if p.name != "note.md"]
    assert leftover == []


# Frontmatter exercising every shape a line-based patch must leave alone:
# an ISO datetime, a double-quoted string, a flow-style list, a nested
# mapping (with a key name — ``verified``— that collides with a top-level
# key we upsert elsewhere), and a folded block scalar.
_RICH_FRONTMATTER = (
    "---\n"
    "creator: agent-1\n"
    'created: 2026-03-14T17:35:00-00:00\n'
    'claim: "matmul inner-loop tiling at tile=32 improves score"\n'
    "supersedes: [research/old-idea.md]\n"
    "evidence:\n"
    "  attempt: 7b1e4d\n"
    "  verified: true\n"
    "summary: >\n"
    "  This is a folded\n"
    "  multiline scalar that\n"
    "  spans several lines.\n"
    "---\n"
    "\n"
    "# Title\n"
    "Body text.\n"
)


def test_upsert_frontmatter_preserves_rich_yaml_byte_for_byte(tmp_path):
    note = tmp_path / "note.md"
    _write_note(note, _RICH_FRONTMATTER)

    upsert_frontmatter(note, {"coral_verified": True, "coral_confidence": "high"})
    new_text = note.read_text()

    # Every original line survives byte-for-byte, untouched.
    for original_line in _RICH_FRONTMATTER.splitlines():
        if original_line in ("---", ""):
            continue
        assert original_line in new_text, f"line mutated or dropped: {original_line!r}"

    # New keys were appended inside the frontmatter block (before the
    # closing '---'), not into the body.
    _, front, body = new_text.split("---\n", 2)
    assert "coral_verified: true" in front
    assert "coral_confidence: high" in front
    assert "coral_verified" not in body
    assert "coral_confidence" not in body


def test_upsert_frontmatter_replace_path_touches_only_that_line(tmp_path):
    note = tmp_path / "note.md"
    _write_note(note, _RICH_FRONTMATTER)

    upsert_frontmatter(note, {"coral_reason": "matches attempt 7b1e4d"})
    first_text = note.read_text()
    assert "coral_reason: matches attempt 7b1e4d" in first_text

    upsert_frontmatter(note, {"coral_reason": "score confirmed at 0.42"})
    second_text = note.read_text()

    # Old value gone, new value present, exactly one coral_reason line.
    assert "coral_reason: matches attempt 7b1e4d" not in second_text
    assert "coral_reason: score confirmed at 0.42" in second_text
    assert second_text.count("coral_reason:") == 1

    # Every other original line is still untouched.
    for original_line in _RICH_FRONTMATTER.splitlines():
        if original_line in ("---", ""):
            continue
        assert original_line in second_text, f"line mutated: {original_line!r}"


def test_upsert_frontmatter_nested_key_not_confused_with_top_level(tmp_path):
    note = tmp_path / "note.md"
    _write_note(note, _RICH_FRONTMATTER)

    # "verified" only exists nested inside evidence: — there is no top-level
    # "verified:" key yet. Upserting it must append a new top-level line and
    # must NOT touch (or match against) the nested "  verified: true" line.
    upsert_frontmatter(note, {"verified": "pending"})
    new_text = note.read_text()

    assert "  verified: true\n" in new_text  # nested line untouched
    front = new_text.split("---\n", 2)[1]
    front_lines = front.splitlines()
    top_level_verified = [ln for ln in front_lines if ln.startswith("verified:")]
    assert top_level_verified == ["verified: pending"]


# --------------------------------------------------------------------------- #
# Task 2 — format_notes_list status token
# --------------------------------------------------------------------------- #


def test_format_notes_list_unchanged_without_coral_fields(tmp_path):
    (tmp_path / "public" / "notes").mkdir(parents=True)
    notes_file = tmp_path / "public" / "notes" / "notes.md"
    notes_file.write_text(
        "## [2026-03-11] ReLU works better\nDetails about ReLU activation...\n"
    )

    entries = list_notes(tmp_path)
    formatted = format_notes_list(entries)

    assert formatted == "  1. [2026-03-11] ReLU works better (unknown)"


def test_format_notes_list_shows_verified_status(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    notes_dir.mkdir(parents=True)
    (notes_dir / "a.md").write_text(
        "---\ncreator: agent-1\ncoral_verified: true\ncoral_confidence: high\n---\n\n# Verified note\nBody.\n"
    )

    entries = list_notes(tmp_path)
    formatted = format_notes_list(entries)

    assert formatted.endswith("[verified/high]")


def test_format_notes_list_shows_refuted_status(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    notes_dir.mkdir(parents=True)
    (notes_dir / "a.md").write_text(
        "---\ncreator: agent-1\ncoral_verified: false\n---\n\n# Refuted note\nBody.\n"
    )

    entries = list_notes(tmp_path)
    formatted = format_notes_list(entries)

    assert formatted.endswith("[refuted]")


def test_format_notes_list_shows_unverified_status(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    notes_dir.mkdir(parents=True)
    (notes_dir / "a.md").write_text(
        "---\ncreator: agent-1\ncoral_confidence: medium\n---\n\n# Pending note\nBody.\n"
    )

    entries = list_notes(tmp_path)
    formatted = format_notes_list(entries)

    assert formatted.endswith("[unverified]")


# --------------------------------------------------------------------------- #
# Task 3 — verify_note()
# --------------------------------------------------------------------------- #

_FULL_HASH = "7b1e4d001122334455667788990011223344aabb"
_SHORT_HASH = _FULL_HASH[:12]


def _make_attempt(
    commit: str,
    agent: str = "island-0-agent-2",
    score: float | None = 0.42,
    metadata: dict | None = None,
) -> Attempt:
    return Attempt(
        commit_hash=commit,
        agent_id=agent,
        title="a change",
        score=score,
        status="improved" if score is not None else "pending",
        parent_hash=None,
        timestamp="2026-03-14T17:00:00-00:00",
        metadata=metadata or {},
    )


def _write_note_file(path: Path, frontmatter: str, body: str = "# Title\nBody text.\n") -> Path:
    _write_note(path, f"---\n{frontmatter}\n---\n\n{body}")
    return path


def test_verify_note_matching_creator_and_score_is_verified_high(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\n"
        f"claim: matmul tiling helps\n"
        "evidence:\n"
        f"  attempt: {_SHORT_HASH}\n"
        "  score: \"0.4200\"\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified is True
    assert verdict.confidence == "high"
    assert "match" in verdict.reason


def test_verify_note_no_evidence_is_unverifiable_medium(tmp_path):
    note = _write_note_file(
        tmp_path / "public" / "notes" / "synthesis.md",
        "creator: island-0-agent-2\ntype: synthesis\nclaim: general pattern across attempts\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified == "unverifiable"
    assert verdict.confidence == "medium"
    assert "no evidence cited" in verdict.reason


def test_verify_note_wrong_creator_is_false_low(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-2", score=0.42))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-9\n"
        "evidence:\n"
        f"  attempt: {_SHORT_HASH}\n"
        "  score: \"0.4200\"\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified is False
    assert verdict.confidence == "low"
    assert "island-0-agent-9" in verdict.reason
    assert "island-0-agent-2" in verdict.reason


def test_verify_note_mismatched_score_is_false_low(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\n"
        "evidence:\n"
        f"  attempt: {_SHORT_HASH}\n"
        "  score: \"0.99\"\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified is False
    assert verdict.confidence == "low"
    assert "0.99" in verdict.reason


def test_verify_note_refuted_with_valid_evidence_stays_verified_but_low(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\n"
        "status: refuted\n"
        "evidence:\n"
        f"  attempt: {_SHORT_HASH}\n"
        "  score: \"0.4200\"\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified is True
    assert verdict.confidence == "low"
    assert "refuted" in verdict.reason


def test_verify_note_unscored_attempt_is_unverifiable(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=None))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\nevidence:\n  attempt: " + _SHORT_HASH + "\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified == "unverifiable"
    assert verdict.confidence == "medium"


def test_verify_note_short_hash_prefix_resolves_uniquely(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    # A second, unrelated attempt with a different prefix must not interfere.
    write_attempt(tmp_path, _make_attempt("ffffffff0000000000000000000000000000ff", score=0.1))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\n"
        "evidence:\n"
        f"  attempt: {_SHORT_HASH}\n"
        "  score: \"0.4200\"\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified is True
    assert verdict.confidence == "high"


def test_verify_note_ambiguous_prefix_is_unverifiable(tmp_path):
    prefix = "aaaaaaaaaaaa"  # 12 chars, shared by both full hashes below
    write_attempt(tmp_path, _make_attempt(prefix + "1111111111111111111111111111", score=0.42))
    write_attempt(tmp_path, _make_attempt(prefix + "2222222222222222222222222222", score=0.5))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\nevidence:\n  attempt: " + prefix + "\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified == "unverifiable"
    assert verdict.confidence == "medium"
    assert "ambiguous" in verdict.reason or "not found" in verdict.reason


def test_verify_note_no_frontmatter_block_is_unverifiable_medium(tmp_path):
    # No leading '---' at all — never even looks like a frontmatter block.
    note = tmp_path / "public" / "notes" / "a.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Just a title\nNo frontmatter here, straight into the body.\n")

    verdict = verify_note(note, tmp_path)

    assert verdict.verified == "unverifiable"
    assert verdict.confidence == "medium"
    assert "frontmatter" in verdict.reason


def test_verify_note_unterminated_frontmatter_block_is_unverifiable_medium(tmp_path):
    # Opens with '---' but never closes it — _parse_frontmatter can't find
    # the block and verify_note must go through the real code path (not a
    # direct _parse_frontmatter call) and still land on unverifiable/medium.
    note = tmp_path / "public" / "notes" / "a.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(
        "---\ncreator: island-0-agent-2\nevidence:\n  attempt: " + _SHORT_HASH + "\n\n"
        "# Title\nBody, but the frontmatter block was never closed.\n"
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified == "unverifiable"
    assert verdict.confidence == "medium"
    assert "frontmatter" in verdict.reason


def test_verify_note_mismatch_overrides_refuted_precedence(tmp_path):
    # A genuinely wrong evidence.score must win over the self-declared
    # "refuted" status: verified=False/low, NOT True/low. Otherwise a note
    # could hide bogus evidence behind an honest-looking refuted label.
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\n"
        "status: refuted\n"
        "evidence:\n"
        f"  attempt: {_SHORT_HASH}\n"
        "  score: \"0.99\"\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified is False
    assert verdict.confidence == "low"


def test_verify_note_tune_budget_class_with_real_score_is_unverifiable(tmp_path):
    # Distinct from the unscored case: this attempt IS scored, but it's a
    # tune sweep, not a real submission — must not be treated as evidence.
    write_attempt(
        tmp_path, _make_attempt(_FULL_HASH, score=0.42, metadata={"budget_class": "tune"})
    )
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\nevidence:\n  attempt: " + _SHORT_HASH + "\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified == "unverifiable"
    assert verdict.confidence == "medium"


def test_verify_note_wrong_score_delta_does_not_affect_verdict(tmp_path):
    # score_delta is a delta between two attempts, not a score against this
    # one — it must never be checked, even when it's obviously wrong.
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\n"
        "evidence:\n"
        f"  attempt: {_SHORT_HASH}\n"
        "  score_delta: 999.0\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified is True
    assert verdict.confidence == "high"


def test_verify_note_full_hash_citation_resolves_exact_match(tmp_path):
    # Cite the full 40-char commit hash directly (not a short prefix) —
    # exercises the exact-match path of _resolve_attempt_hash.
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    note = _write_note_file(
        tmp_path / "public" / "notes" / "a.md",
        "creator: island-0-agent-2\n"
        "evidence:\n"
        f"  attempt: {_FULL_HASH}\n"
        "  score: \"0.4200\"\n",
    )

    verdict = verify_note(note, tmp_path)

    assert verdict.verified is True
    assert verdict.confidence == "high"


# --------------------------------------------------------------------------- #
# Task 4 — group_notes()
# --------------------------------------------------------------------------- #


def _note_and_meta(path: Path) -> tuple[Path, dict]:
    """Mirror how a real caller would drive group_notes: parse frontmatter once."""
    meta, _ = _parse_frontmatter(path.read_text())
    return path, meta


def test_group_notes_rule2_similar_tags_forms_one_group(tmp_path):
    # Clarke-Wright-like pair: different attempt hashes, tags nearly
    # identical ({cw,2opt,relocate,swap} vs {cw,2opt,relocate,or-opt} ->
    # jaccard 3/5 = 0.6 >= 0.5) -> one group via Rule 2.
    notes_dir = tmp_path / "public" / "notes"
    a = _write_note_file(
        notes_dir / "a.md",
        "creator: agent-1\n"
        "created: 2026-03-10T00:00:00-00:00\n"
        "tags: [cw, 2opt, relocate, swap]\n"
        "evidence:\n  attempt: aaaa1111\n",
        body="# Clarke-Wright with swap\nEarlier attempt.\n",
    )
    b = _write_note_file(
        notes_dir / "b.md",
        "creator: agent-2\n"
        "created: 2026-03-12T00:00:00-00:00\n"
        "tags: [cw, 2opt, relocate, or-opt]\n"
        "evidence:\n  attempt: bbbb2222\n",
        body="# Clarke-Wright with or-opt\nLater attempt.\n",
    )
    notes = [_note_and_meta(a), _note_and_meta(b)]
    verdicts = {
        a: Verdict(verified=True, confidence="high", reason="ok"),
        b: Verdict(verified="unverifiable", confidence="medium", reason="pending"),
    }

    groups = group_notes(notes, verdicts)

    assert len(groups) == 1
    # a is the better-verified one (True beats "unverifiable") -> representative.
    assert groups[0].representative == a
    assert groups[0].see_also == [b]


def test_group_notes_rule1_distinct_prefixes_resolve_to_same_attempt(tmp_path):
    # Two DIFFERENT-LENGTH short prefixes (8 chars vs 16 chars) citing the
    # same underlying attempt must both resolve to the same full hash and
    # merge via Rule 1 -- not just the trivial short-vs-full-hash case.
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    notes_dir = tmp_path / "public" / "notes"
    prefix8 = _FULL_HASH[:8]
    prefix16 = _FULL_HASH[:16]
    assert prefix8 != prefix16
    a = _write_note_file(
        notes_dir / "a.md",
        f"creator: agent-1\ncreated: 2026-03-10T00:00:00-00:00\nevidence:\n  attempt: {prefix8}\n",
        body="# Note A\nBody.\n",
    )
    b = _write_note_file(
        notes_dir / "b.md",
        f"creator: agent-1\ncreated: 2026-03-11T00:00:00-00:00\nevidence:\n  attempt: {prefix16}\n",
        body="# Note B\nBody.\n",
    )
    notes = [_note_and_meta(a), _note_and_meta(b)]
    verdicts = {
        a: Verdict(verified=True, confidence="high", reason="ok"),
        b: Verdict(verified=True, confidence="high", reason="ok"),
    }

    groups = group_notes(notes, verdicts, coral_dir=tmp_path)

    assert len(groups) == 1
    # Same verdict tier -> most recent (b) wins representative.
    assert groups[0].representative == b
    assert groups[0].see_also == [a]


def test_group_notes_disjoint_notes_stay_singletons(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    a = _write_note_file(
        notes_dir / "a.md",
        "creator: agent-1\ntags: [x, y]\nevidence:\n  attempt: aaaa1111\n",
        body="# A\nBody.\n",
    )
    b = _write_note_file(
        notes_dir / "b.md",
        "creator: agent-2\ntags: [z, w]\nevidence:\n  attempt: bbbb2222\n",
        body="# B\nBody.\n",
    )
    notes = [_note_and_meta(a), _note_and_meta(b)]
    verdicts = {
        a: Verdict(verified=True, confidence="high", reason="ok"),
        b: Verdict(verified=True, confidence="high", reason="ok"),
    }

    groups = group_notes(notes, verdicts)

    assert len(groups) == 2
    assert {g.representative for g in groups} == {a, b}
    assert all(g.see_also == [] for g in groups)


def test_group_notes_transitive_merge_across_rules(tmp_path):
    # A~B via Rule 1 (same attempt hash), B~C via Rule 2 (tags jaccard 0.5)
    # -> one group of three, even though A and C share neither.
    notes_dir = tmp_path / "public" / "notes"
    a = _write_note_file(
        notes_dir / "a.md",
        "creator: agent-1\ncreated: 2026-03-10T00:00:00-00:00\nevidence:\n  attempt: cccc3333\n",
        body="# A\nBody.\n",
    )
    b = _write_note_file(
        notes_dir / "b.md",
        "creator: agent-1\ncreated: 2026-03-11T00:00:00-00:00\n"
        "tags: [p, q, r]\nevidence:\n  attempt: cccc3333\n",
        body="# B\nBody.\n",
    )
    c = _write_note_file(
        notes_dir / "c.md",
        "creator: agent-1\ncreated: 2026-03-12T00:00:00-00:00\ntags: [p, q, s]\n",
        body="# C\nBody.\n",
    )
    notes = [_note_and_meta(a), _note_and_meta(b), _note_and_meta(c)]
    verdicts = {
        a: Verdict(verified=True, confidence="high", reason="ok"),
        b: Verdict(verified=True, confidence="high", reason="ok"),
        c: Verdict(verified="unverifiable", confidence="medium", reason="no evidence cited"),
    }

    groups = group_notes(notes, verdicts)

    assert len(groups) == 1
    assert {groups[0].representative, *groups[0].see_also} == {a, b, c}


def test_group_notes_jaccard_exactly_half_groups(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    a = _write_note_file(
        notes_dir / "a.md", "creator: agent-1\ntags: [a, b]\n", body="# A\nBody.\n"
    )
    b = _write_note_file(
        notes_dir / "b.md", "creator: agent-1\ntags: [a]\n", body="# B\nBody.\n"
    )
    notes = [_note_and_meta(a), _note_and_meta(b)]
    verdicts = {
        a: Verdict(verified=True, confidence="high", reason="ok"),
        b: Verdict(verified=True, confidence="high", reason="ok"),
    }

    # {a,b} vs {a}: intersection 1, union 2 -> jaccard exactly 0.5 -> groups.
    groups = group_notes(notes, verdicts)

    assert len(groups) == 1


def test_group_notes_jaccard_just_below_half_does_not_group(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    a = _write_note_file(
        notes_dir / "a.md", "creator: agent-1\ntags: [a, b, c]\n", body="# A\nBody.\n"
    )
    b = _write_note_file(
        notes_dir / "b.md", "creator: agent-1\ntags: [a, d, e]\n", body="# B\nBody.\n"
    )
    notes = [_note_and_meta(a), _note_and_meta(b)]
    verdicts = {
        a: Verdict(verified=True, confidence="high", reason="ok"),
        b: Verdict(verified=True, confidence="high", reason="ok"),
    }

    # {a,b,c} vs {a,d,e}: intersection 1, union 5 -> jaccard 0.2 < 0.5 -> no group.
    groups = group_notes(notes, verdicts)

    assert len(groups) == 2


def test_group_notes_empty_tags_never_group_via_rule2(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    a = _write_note_file(notes_dir / "a.md", "creator: agent-1\n", body="# A\nBody.\n")
    b = _write_note_file(notes_dir / "b.md", "creator: agent-2\n", body="# B\nBody.\n")
    notes = [_note_and_meta(a), _note_and_meta(b)]
    verdicts = {
        a: Verdict(verified=True, confidence="high", reason="ok"),
        b: Verdict(verified=True, confidence="high", reason="ok"),
    }

    groups = group_notes(notes, verdicts)

    assert len(groups) == 2


# --------------------------------------------------------------------------- #
# Task 5 — rank_groups() + render_index()
# --------------------------------------------------------------------------- #


def test_rank_groups_orders_by_tier_over_recency():
    high = Path("verified_high.md")
    unverifiable = Path("unverifiable.md")
    refuted = Path("refuted.md")
    failed = Path("failed.md")

    # Deliberately reverse chronological order so tier (not recency) has to
    # be the thing that produces the expected order.
    groups = [
        Group(representative=failed, see_also=[], recency=datetime(2026, 3, 15, tzinfo=UTC)),
        Group(representative=refuted, see_also=[], recency=datetime(2026, 3, 14, tzinfo=UTC)),
        Group(representative=unverifiable, see_also=[], recency=datetime(2026, 3, 13, tzinfo=UTC)),
        Group(representative=high, see_also=[], recency=datetime(2026, 3, 12, tzinfo=UTC)),
    ]
    verdicts = {
        high: Verdict(verified=True, confidence="high", reason="ok"),
        unverifiable: Verdict(verified="unverifiable", confidence="medium", reason="pending"),
        refuted: Verdict(verified=True, confidence="low", reason="self-declared refuted"),
        failed: Verdict(verified=False, confidence="low", reason="score mismatch"),
    }

    ranked = rank_groups(groups, verdicts)

    assert [g.representative for g in ranked] == [high, unverifiable, refuted, failed]


def test_rank_groups_recency_breaks_ties_within_tier():
    older = Path("older.md")
    newer = Path("newer.md")
    groups = [
        Group(representative=older, see_also=[], recency=datetime(2026, 1, 1, tzinfo=UTC)),
        Group(representative=newer, see_also=[], recency=datetime(2026, 6, 1, tzinfo=UTC)),
    ]
    verdicts = {
        older: Verdict(verified=True, confidence="high", reason="ok"),
        newer: Verdict(verified=True, confidence="high", reason="ok"),
    }

    ranked = rank_groups(groups, verdicts)

    assert [g.representative for g in ranked] == [newer, older]


def test_render_index_status_seealso_bottom_placement_and_header(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    rep = _write_note_file(
        notes_dir / "rep.md",
        "creator: agent-1\ncreated: 2026-03-12T00:00:00-00:00\n",
        body="# Representative note\nBody.\n",
    )
    member = _write_note_file(
        notes_dir / "member.md",
        "creator: agent-2\ncreated: 2026-03-10T00:00:00-00:00\n",
        body="# See-also note\nBody.\n",
    )
    refuted_note = _write_note_file(
        notes_dir / "refuted.md",
        "creator: agent-3\ncreated: 2026-03-09T00:00:00-00:00\n",
        body="# Refuted note\nBody.\n",
    )
    failed_note = _write_note_file(
        notes_dir / "failed.md",
        "creator: agent-4\ncreated: 2026-03-08T00:00:00-00:00\n",
        body="# Failed note\nBody.\n",
    )

    groups = [
        Group(representative=rep, see_also=[member], recency=datetime(2026, 3, 12, tzinfo=UTC)),
        Group(representative=refuted_note, see_also=[], recency=datetime(2026, 3, 9, tzinfo=UTC)),
        Group(representative=failed_note, see_also=[], recency=datetime(2026, 3, 8, tzinfo=UTC)),
    ]
    verdicts = {
        rep: Verdict(verified=True, confidence="high", reason="ok"),
        member: Verdict(verified=True, confidence="high", reason="ok"),
        refuted_note: Verdict(verified=True, confidence="low", reason="self-declared refuted"),
        failed_note: Verdict(verified=False, confidence="low", reason="score mismatch"),
    }

    ranked = rank_groups(groups, verdicts)
    text = render_index(ranked, verdicts, base_dir=notes_dir)

    # Generated-file header, agents shouldn't hand-edit it.
    assert "GENERATED" in text
    assert "hand-edit" in text.lower()

    # Status column, wording aligned with format_notes_list's tokens.
    assert "[verified/high]" in text
    assert "[refuted]" in text
    assert "[failed]" in text

    # See-also is an indented subline directly under its representative;
    # refuted/failed land at the bottom, mirroring the ranking.
    idx_rep = text.index("Representative note")
    idx_member = text.index("See-also note")
    idx_refuted = text.index("Refuted note")
    idx_failed = text.index("Failed note")
    assert idx_rep < idx_member < idx_refuted < idx_failed

    seealso_line = next(ln for ln in text.splitlines() if "See-also note" in ln)
    assert seealso_line.startswith("    ")
    # Link is relative to base_dir (member.md lives directly in notes_dir),
    # POSIX-style, never the absolute filesystem path.
    assert "(member.md)" in seealso_line
    assert str(member) not in text

    # Deterministic: same input -> byte-identical output.
    assert render_index(ranked, verdicts, base_dir=notes_dir) == text


def test_render_index_missing_member_file_does_not_crash(tmp_path):
    notes_dir = tmp_path / "public" / "notes"
    rep = _write_note_file(
        notes_dir / "rep.md",
        "creator: agent-1\ncreated: 2026-03-12T00:00:00-00:00\n",
        body="# Representative note\nBody.\n",
    )
    # A see-also member whose file was deleted/moved after grouping.
    missing_member = notes_dir / "missing.md"
    assert not missing_member.exists()

    groups = [
        Group(
            representative=rep,
            see_also=[missing_member],
            recency=datetime(2026, 3, 12, tzinfo=UTC),
        )
    ]
    verdicts = {rep: Verdict(verified=True, confidence="high", reason="ok")}

    text = render_index(groups, verdicts, base_dir=notes_dir)

    # Representative still renders normally.
    assert "Representative note" in text
    # Missing member degrades to its filename stem instead of crashing.
    assert "missing" in text
    assert "(missing.md)" in text


# --------------------------------------------------------------------------- #
# Task 6 — harvest_drafts() / stamp_verdicts() / generate_notes_view()        #
# --------------------------------------------------------------------------- #


def _shared_and_view(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Set up a (public_root, shared_notes_dir, view_dir) triple that mirrors
    the real layout, but with view_dir deliberately NOT nested under
    public_root — the harvest/serve functions must never assume that."""
    public_root = tmp_path / "public"
    shared_notes_dir = public_root / "notes"
    shared_notes_dir.mkdir(parents=True)
    view_dir = tmp_path / "agent-view" / "notes"
    view_dir.mkdir(parents=True)
    return public_root, shared_notes_dir, view_dir


def test_harvest_new_agent_note_lands_in_shared_and_survives_regeneration(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    draft = view_dir / "agent-note.md"
    draft.write_text("---\ncreator: agent-1\n---\n\n# Agent Note\nFresh finding.\n")

    manifest = load_manifest(public_root, "agent-1")
    assert manifest == {}

    harvested = harvest_drafts(view_dir, shared_notes_dir, manifest)

    assert harvested == ["agent-note.md"]
    shared_copy = shared_notes_dir / "agent-note.md"
    assert shared_copy.read_text() == draft.read_text()

    groups = group_notes([_note_and_meta(shared_copy)], {})
    ranked = rank_groups(groups, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked)

    assert (view_dir / "agent-note.md").read_text() == draft.read_text()


def test_harvest_modified_note_is_harvested_not_clobbered(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    shared = shared_notes_dir / "a.md"
    shared.write_text("---\ncreator: agent-1\n---\n\n# Title\nOriginal body.\n")

    groups = group_notes([_note_and_meta(shared)], {})
    ranked = rank_groups(groups, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked)

    manifest = load_manifest(public_root, "agent-1")
    assert "a.md" in manifest

    view_copy = view_dir / "a.md"
    view_copy.write_text("---\ncreator: agent-1\n---\n\n# Title\nAgent edited body.\n")

    harvested = harvest_drafts(view_dir, shared_notes_dir, manifest)

    assert harvested == ["a.md"]
    assert "Agent edited body." in shared.read_text()
    assert "Original body." not in shared.read_text()


def test_generate_notes_view_leaves_no_tmp_debris(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    shared = shared_notes_dir / "a.md"
    shared.write_text("---\ncreator: agent-1\n---\n\n# Title\nBody.\n")

    groups = group_notes([_note_and_meta(shared)], {})
    ranked = rank_groups(groups, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked)

    assert list(view_dir.rglob("*.tmp")) == []
    assert list((public_root / ".publication").rglob("*.tmp")) == []


def test_generate_notes_view_second_pass_with_no_changes_writes_nothing(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    shared = shared_notes_dir / "a.md"
    shared.write_text("---\ncreator: agent-1\n---\n\n# Title\nBody.\n")

    groups = group_notes([_note_and_meta(shared)], {})
    ranked = rank_groups(groups, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked)

    note_mtime = (view_dir / "a.md").stat().st_mtime_ns
    index_mtime = (view_dir / "index.md").stat().st_mtime_ns
    manifest_path = public_root / ".publication" / "agent-1.json"
    manifest_mtime = manifest_path.stat().st_mtime_ns
    manifest_before = manifest_path.read_text()

    groups2 = group_notes([_note_and_meta(shared)], {})
    ranked2 = rank_groups(groups2, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked2)

    assert (view_dir / "a.md").stat().st_mtime_ns == note_mtime
    assert (view_dir / "index.md").stat().st_mtime_ns == index_mtime
    assert manifest_path.stat().st_mtime_ns == manifest_mtime
    assert manifest_path.read_text() == manifest_before


def test_index_md_edits_not_harvested_and_get_overwritten(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    shared = shared_notes_dir / "a.md"
    shared.write_text("---\ncreator: agent-1\n---\n\n# Title\nBody.\n")

    groups = group_notes([_note_and_meta(shared)], {})
    ranked = rank_groups(groups, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked)

    (view_dir / "index.md").write_text("# hacked index\n")

    manifest = load_manifest(public_root, "agent-1")
    harvested = harvest_drafts(view_dir, shared_notes_dir, manifest)

    assert "index.md" not in harvested
    assert not (shared_notes_dir / "index.md").exists()

    groups2 = group_notes([_note_and_meta(shared)], {})
    ranked2 = rank_groups(groups2, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked2)

    regenerated = (view_dir / "index.md").read_text()
    assert "hacked index" not in regenerated
    assert "GENERATED" in regenerated


def test_see_also_stub_present_in_view_but_stripped_on_harvest(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    rep = shared_notes_dir / "rep.md"
    rep.write_text(
        "---\ncreator: agent-1\ncreated: 2026-03-12T00:00:00-00:00\ntags: [x, y]\n---\n\n"
        "# Representative\nBody.\n"
    )
    member = shared_notes_dir / "member.md"
    member.write_text(
        "---\ncreator: agent-1\ncreated: 2026-03-10T00:00:00-00:00\ntags: [x, y]\n---\n\n"
        "# Member\nBody.\n"
    )

    notes = [_note_and_meta(rep), _note_and_meta(member)]
    verdicts = {
        rep: Verdict(verified=True, confidence="high", reason="ok"),
        member: Verdict(verified=True, confidence="high", reason="ok"),
    }
    groups = group_notes(notes, verdicts)
    ranked = rank_groups(groups, verdicts)
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", verdicts, ranked)

    view_rep = view_dir / "rep.md"
    view_text = view_rep.read_text()
    assert "<!-- coral:see-also -->" in view_text
    assert "member.md" in view_text

    # Agent edits the representative's view copy (below the stub) -> forces a harvest.
    view_rep.write_text(view_text.replace("Body.", "Body. Extra agent text."))

    manifest = load_manifest(public_root, "agent-1")
    harvested = harvest_drafts(view_dir, shared_notes_dir, manifest)

    assert "rep.md" in harvested
    shared_text = rep.read_text()
    assert "<!-- coral:see-also -->" not in shared_text
    assert "/coral:see-also" not in shared_text
    assert "Extra agent text." in shared_text


def test_prune_deleted_shared_note_removed_from_view_only_if_unedited(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    a = shared_notes_dir / "a.md"
    a.write_text("---\ncreator: agent-1\n---\n\n# A\nBody.\n")
    b = shared_notes_dir / "b.md"
    b.write_text("---\ncreator: agent-1\n---\n\n# B\nBody.\n")

    notes = [_note_and_meta(a), _note_and_meta(b)]
    verdicts = {
        a: Verdict(verified=True, confidence="high", reason="ok"),
        b: Verdict(verified=True, confidence="high", reason="ok"),
    }
    groups = group_notes(notes, verdicts)
    ranked = rank_groups(groups, verdicts)
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", verdicts, ranked)

    assert (view_dir / "a.md").exists()
    assert (view_dir / "b.md").exists()

    # Agent edits the view copy of b.md (never harvested) -> its hash no
    # longer matches the manifest entry recorded for it.
    (view_dir / "b.md").write_text("agent edit, not yet harvested\n")

    a.unlink()
    b.unlink()

    groups2 = group_notes([], {})
    ranked2 = rank_groups(groups2, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked2)

    assert not (view_dir / "a.md").exists()  # unedited since written -> pruned
    assert (view_dir / "b.md").exists()  # edited since written -> left alone


def test_stamp_verdicts_skips_unchanged_and_preserves_checked_at(tmp_path):
    public_root, shared_notes_dir, _view_dir = _shared_and_view(tmp_path)
    note = shared_notes_dir / "a.md"
    note.write_text("---\ncreator: agent-1\n---\n\n# Title\nBody.\n")

    verdict = Verdict(verified=True, confidence="high", reason="evidence matches attempt")
    changed = stamp_verdicts(shared_notes_dir, {note: verdict})
    assert changed == [note]

    meta_first, _ = _parse_frontmatter(note.read_text())
    first_checked_at = meta_first["coral_checked_at"]
    assert meta_first["coral_verified"] is True

    # Re-stamp with the identical verdict at a different "now" -> no-op;
    # coral_checked_at must not drift forward.
    changed2 = stamp_verdicts(
        shared_notes_dir, {note: verdict}, now=datetime(2030, 1, 1, tzinfo=UTC)
    )
    assert changed2 == []
    meta_second, _ = _parse_frontmatter(note.read_text())
    assert meta_second["coral_checked_at"] == first_checked_at


# --------------------------------------------------------------------------- #
# Task 7 — skills mirror                                                      #
# --------------------------------------------------------------------------- #


def _shared_and_view_skills(tmp_path: Path) -> tuple[Path, Path, Path]:
    public_root = tmp_path / "public"
    shared_skills_dir = public_root / "skills"
    shared_skills_dir.mkdir(parents=True)
    view_skills_dir = tmp_path / "agent-view" / "skills"
    view_skills_dir.mkdir(parents=True)
    return public_root, shared_skills_dir, view_skills_dir


def test_skills_shared_dir_mirrored_into_view(tmp_path):
    public_root, shared_skills_dir, view_skills_dir = _shared_and_view_skills(tmp_path)
    skill_dir = shared_skills_dir / "my-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# My Skill\n")

    harvested = generate_skills_view(view_skills_dir, shared_skills_dir, public_root, "agent-1")

    assert harvested == []
    assert (view_skills_dir / "my-skill" / "SKILL.md").read_text() == "# My Skill\n"


def test_skills_agent_written_file_harvested_into_shared_and_preserved(tmp_path):
    public_root, shared_skills_dir, view_skills_dir = _shared_and_view_skills(tmp_path)
    skill_dir = shared_skills_dir / "my-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# My Skill\n")
    generate_skills_view(view_skills_dir, shared_skills_dir, public_root, "agent-1")

    new_skill_dir = view_skills_dir / "new-skill"
    new_skill_dir.mkdir()
    (new_skill_dir / "SKILL.md").write_text("# New Skill\n")
    (new_skill_dir / "helper.py").write_bytes(b"def run():\n    pass\n")

    harvested = generate_skills_view(view_skills_dir, shared_skills_dir, public_root, "agent-1")

    assert set(harvested) == {"new-skill/SKILL.md", "new-skill/helper.py"}
    assert (shared_skills_dir / "new-skill" / "SKILL.md").read_text() == "# New Skill\n"
    assert (shared_skills_dir / "new-skill" / "helper.py").read_bytes() == b"def run():\n    pass\n"
    # Still present in the view: mirrored back in the same pass.
    assert (view_skills_dir / "new-skill" / "helper.py").exists()


def test_harvest_skills_directly_returns_only_actually_written_paths(tmp_path):
    public_root, shared_skills_dir, view_skills_dir = _shared_and_view_skills(tmp_path)
    (view_skills_dir / "s1").mkdir()
    (view_skills_dir / "s1" / "SKILL.md").write_text("# S1\n")

    manifest = load_manifest(public_root, "agent-1", kind="skills")
    harvested = harvest_skills(view_skills_dir, shared_skills_dir, manifest)

    assert harvested == ["s1/SKILL.md"]
    assert (shared_skills_dir / "s1" / "SKILL.md").read_text() == "# S1\n"


# --------------------------------------------------------------------------- #
# Task 6/7 — first-run migration (view dir starts as a copy of shared)        #
# --------------------------------------------------------------------------- #


def test_first_run_migration_harvests_nothing_and_regenerates_cleanly(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    shared = shared_notes_dir / "a.md"
    shared_text = "---\ncreator: agent-1\n---\n\n# Title\nBody.\n"
    shared.write_text(shared_text)

    # Simulate the post-symlink state: view_dir already holds a byte-identical
    # copy of shared content, and no manifest has ever been written.
    (view_dir / "a.md").write_text(shared_text)

    manifest = load_manifest(public_root, "agent-1")
    assert manifest == {}

    harvested = harvest_drafts(view_dir, shared_notes_dir, manifest)

    assert harvested == []
    assert shared.read_text() == shared_text  # untouched

    groups = group_notes([_note_and_meta(shared)], {})
    ranked = rank_groups(groups, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked)

    assert (view_dir / "a.md").read_text() == shared_text
    assert (view_dir / "index.md").exists()


# --------------------------------------------------------------------------- #
# Regression: clobber window (agent edit lands between harvest and copy-back) #
# --------------------------------------------------------------------------- #


def test_notes_clobber_window_edit_survives_and_is_harvested_next_pass(tmp_path):
    public_root, shared_notes_dir, view_dir = _shared_and_view(tmp_path)
    shared = shared_notes_dir / "a.md"
    shared.write_text("---\ncreator: agent-1\n---\n\n# Title\nBody v1.\n")

    groups = group_notes([_note_and_meta(shared)], {})
    ranked = rank_groups(groups, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked)

    # Pass N: harvest runs first and sees nothing new (view still matches
    # what the framework wrote)...
    manifest = load_manifest(public_root, "agent-1")
    harvest_drafts(view_dir, shared_notes_dir, manifest)

    # ...but before generate_notes_view's copy-back runs, the agent writes a
    # NEW edit directly into the view -- the clobber window this test covers.
    view_note = view_dir / "a.md"
    view_note.write_text("---\ncreator: agent-1\n---\n\n# Title\nBody v2 -- mid-pass agent edit.\n")

    groups2 = group_notes([_note_and_meta(shared)], {})
    ranked2 = rank_groups(groups2, {})
    generate_notes_view(view_dir, shared_notes_dir, public_root, "agent-1", {}, ranked2)

    # The mid-pass edit must survive -- not be clobbered by the framework's
    # (stale, pre-edit) copy-back write.
    assert "Body v2" in view_note.read_text()
    # And shared state must NOT have silently absorbed the framework's write
    # as if it were the agent's edit -- it still holds what harvest_drafts
    # actually harvested this pass (v1; v2 arrived after harvest ran).
    assert "Body v1" in shared.read_text()

    # Next pass: harvest_drafts() must pick up the mid-pass edit, because the
    # manifest entry for it was NOT overwritten with the (unwritten) v1 hash.
    manifest2 = load_manifest(public_root, "agent-1")
    harvested = harvest_drafts(view_dir, shared_notes_dir, manifest2)

    assert "a.md" in harvested
    assert "Body v2" in shared.read_text()


def test_skills_clobber_window_edit_survives_and_is_harvested_next_pass(tmp_path, monkeypatch):
    import coral.hub.publication as publication_mod

    public_root, shared_skills_dir, view_skills_dir = _shared_and_view_skills(tmp_path)
    skill_dir = shared_skills_dir / "my-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("v1\n")
    generate_skills_view(view_skills_dir, shared_skills_dir, public_root, "agent-1")

    real_harvest_skills = publication_mod.harvest_skills

    def _harvest_then_midpass_edit(view_dir, shared_dir, manifest):
        # Run the real harvest first (as generate_skills_view would), then
        # simulate an agent write landing in the window between that
        # harvest and the copy-back mirror that follows in the same pass.
        result = real_harvest_skills(view_dir, shared_dir, manifest)
        (view_dir / "my-skill" / "SKILL.md").write_text("v2 -- mid-pass edit\n")
        return result

    monkeypatch.setattr(publication_mod, "harvest_skills", _harvest_then_midpass_edit)
    try:
        generate_skills_view(view_skills_dir, shared_skills_dir, public_root, "agent-1")
    finally:
        monkeypatch.setattr(publication_mod, "harvest_skills", real_harvest_skills)

    # The mid-pass edit must survive in the view...
    assert (view_skills_dir / "my-skill" / "SKILL.md").read_text() == "v2 -- mid-pass edit\n"
    # ...and shared state must still hold what harvest actually saw (v1).
    assert (shared_skills_dir / "my-skill" / "SKILL.md").read_text() == "v1\n"

    # Next pass: the real harvest_skills() picks up the edit because the
    # manifest wasn't overwritten with the (unwritten) v1 hash.
    harvested = generate_skills_view(view_skills_dir, shared_skills_dir, public_root, "agent-1")

    assert "my-skill/SKILL.md" in harvested
    assert (shared_skills_dir / "my-skill" / "SKILL.md").read_text() == "v2 -- mid-pass edit\n"


# --------------------------------------------------------------------------- #
# Regression: stamp_verdicts() must never write coral_verified: unverifiable  #
# --------------------------------------------------------------------------- #


def test_stamp_verdicts_unverifiable_renders_as_unverified_not_verified(tmp_path):
    public_root, shared_notes_dir, _view_dir = _shared_and_view(tmp_path)
    note = shared_notes_dir / "a.md"
    note.write_text("---\ncreator: agent-1\n---\n\n# Title\nBody.\n")

    verdict = Verdict(verified="unverifiable", confidence="medium", reason="no evidence cited")
    stamp_verdicts(shared_notes_dir, {note: verdict})

    # The literal string "unverifiable" must never land in the frontmatter.
    assert "coral_verified: unverifiable" not in note.read_text()

    entries = list_notes(tmp_path)
    formatted = format_notes_list(entries)

    assert formatted.endswith("[unverified]")
    assert "[verified" not in formatted


def test_stamp_verdicts_transition_from_verified_to_unverifiable_clears_stale_verified(tmp_path):
    public_root, shared_notes_dir, _view_dir = _shared_and_view(tmp_path)
    note = shared_notes_dir / "a.md"
    note.write_text("---\ncreator: agent-1\n---\n\n# Title\nBody.\n")

    stamp_verdicts(
        shared_notes_dir,
        {note: Verdict(verified=True, confidence="high", reason="evidence matches attempt")},
    )
    assert format_notes_list(list_notes(tmp_path)).endswith("[verified/high]")

    # Re-stamp: this pass the citation no longer resolves (e.g. the attempt
    # it cited disappeared). The stale coral_verified: true must not keep
    # rendering the note as verified.
    stamp_verdicts(
        shared_notes_dir,
        {note: Verdict(verified="unverifiable", confidence="medium", reason="cited attempt not found")},
    )
    formatted2 = format_notes_list(list_notes(tmp_path))

    assert formatted2.endswith("[unverified]")
    assert "[verified" not in formatted2


# --------------------------------------------------------------------------- #
# Task 8 — worktree symlinks gated by publication_gate                        #
# --------------------------------------------------------------------------- #


def _seed_state_root(state_root: Path) -> None:
    """Minimal shared-state tree: attempts/logs/heartbeat/eval_logs plumbing
    plus notes/skills seeded with real content, mirroring what
    ``_build_island_subtree`` seeds for a knowledge=True island."""
    for sub in ("attempts", "logs", "heartbeat", "eval_logs"):
        (state_root / sub).mkdir(parents=True, exist_ok=True)
    (state_root / "notes").mkdir(parents=True, exist_ok=True)
    (state_root / "notes" / "note.md").write_text(
        "---\ncreator: agent-1\n---\n\n# Note\nShared finding.\n"
    )
    (state_root / "skills" / "my-skill").mkdir(parents=True, exist_ok=True)
    (state_root / "skills" / "my-skill" / "SKILL.md").write_text("# My Skill\n")


def test_publication_gate_on_seeds_real_notes_and_skills_dirs(tmp_path):
    """Gate ON + knowledge ON: notes/skills become real dirs, seeded byte-
    identical to shared state; the rest of the channel stays symlinked."""
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    _seed_state_root(public)
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=True)

    shared = worktree / ".claude"
    notes_dir = shared / "notes"
    skills_dir = shared / "skills"
    assert notes_dir.is_dir() and not notes_dir.is_symlink()
    assert skills_dir.is_dir() and not skills_dir.is_symlink()
    assert (notes_dir / "note.md").read_text() == (public / "notes" / "note.md").read_text()
    assert (skills_dir / "my-skill" / "SKILL.md").read_text() == "# My Skill\n"

    for item in ("attempts", "logs", "heartbeat", "eval_logs"):
        link = shared / item
        assert link.is_symlink(), f"{item} must remain a symlink under the gate"


def test_publication_gate_off_notes_skills_stay_symlinks(tmp_path):
    """Control arm: gate OFF must be byte-identical to pre-gate behavior --
    notes/skills are plain symlinks, exactly like every other shared item."""
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    _seed_state_root(public)
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=False)

    shared = worktree / ".claude"
    for item in ("notes", "skills"):
        link = shared / item
        assert link.is_symlink(), f"{item} must be a symlink when publication_gate is off"
        assert link.resolve() == (public / item).resolve()


def test_publication_gate_on_knowledge_off_ablation_prunes_notes_skills(tmp_path):
    """knowledge=False wins over the gate: no notes/skills of either kind."""
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    for sub in ("attempts", "logs", "heartbeat", "eval_logs"):
        (public / sub).mkdir(parents=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=False, publication_gate=True)

    shared = worktree / ".claude"
    assert not (shared / "notes").exists()
    assert not (shared / "notes").is_symlink()
    assert not (shared / "skills").exists()
    assert not (shared / "skills").is_symlink()


def test_publication_gate_selfheals_preexisting_symlink_into_seeded_real_dir(tmp_path):
    """A worktree set up before the gate flipped on (or under the gate off)
    has notes/ as a symlink; the next setup_shared_state call with the gate
    on must convert it into a seeded real dir, not leave the stale link."""
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    _seed_state_root(public)
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=False)
    notes_dir = worktree / ".claude" / "notes"
    skills_dir = worktree / ".claude" / "skills"
    assert notes_dir.is_symlink()
    assert skills_dir.is_symlink()

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=True)

    assert notes_dir.is_dir() and not notes_dir.is_symlink()
    assert skills_dir.is_dir() and not skills_dir.is_symlink()
    assert (notes_dir / "note.md").read_text() == (public / "notes" / "note.md").read_text()
    assert (skills_dir / "my-skill" / "SKILL.md").read_text() == "# My Skill\n"


def test_repoint_shared_state_skips_real_dir_notes_and_warns(tmp_path, caplog):
    """The gate is v1 single-island only: repoint_shared_state must not
    rmtree a real notes/ dir (that would destroy un-harvested agent
    drafts) -- it skips that entry and logs a warning instead."""
    coral_dir = tmp_path / ".coral"
    island0 = coral_dir / "islands" / "0"
    _seed_state_root(island0)
    (coral_dir / "islands" / "1").mkdir(parents=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    setup_shared_state(worktree, coral_dir, ".claude", island_id="0", publication_gate=True)
    notes_dir = worktree / ".claude" / "notes"
    assert notes_dir.is_dir() and not notes_dir.is_symlink()
    (notes_dir / "draft.md").write_text("agent draft, not yet harvested\n")

    with caplog.at_level(logging.WARNING):
        repoint_shared_state(worktree, coral_dir, ".claude", new_island_id="1")

    # Skipped: still the same real dir, contents intact.
    assert notes_dir.is_dir() and not notes_dir.is_symlink()
    assert (notes_dir / "draft.md").read_text() == "agent draft, not yet harvested\n"
    assert (notes_dir / "note.md").read_text() == (island0 / "notes" / "note.md").read_text()
    assert any(
        "notes" in record.message and "real directory" in record.message
        for record in caplog.records
    )

    # Everything else still repoints normally to island 1.
    attempts_link = worktree / ".claude" / "attempts"
    assert attempts_link.is_symlink()
    assert attempts_link.resolve() == (coral_dir / "islands" / "1" / "attempts").resolve()
    assert (worktree / ".coral_island").read_text() == "1"


# --------------------------------------------------------------------------- #
# Regression: control-arm lock -- gate OFF must run the legacy self-heal      #
# --------------------------------------------------------------------------- #


def test_publication_gate_off_migrates_preexisting_real_notes_and_skills_dirs(tmp_path):
    """Control-arm lock: mirrors test_workspace.py::test_setup_shared_state_
    migrates_real_roles_dir but for notes/skills. Gate OFF must still run the
    pre-existing, item-agnostic self-heal (migrate a real local dir's
    contents into shared state, then replace it with a symlink) -- exactly
    like every other _SHARED_STATE_ITEMS entry. Regression for a bug where a
    gate-off-only skip silently disabled this migration for notes/skills."""
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    (public / "notes").mkdir(parents=True)
    (public / "skills").mkdir(parents=True)
    worktree = tmp_path / "worktree"
    (worktree / ".claude" / "notes").mkdir(parents=True)
    (worktree / ".claude" / "skills").mkdir(parents=True)
    # An agent wrote directly into a real local dir before the symlink
    # behavior applied here -- must not be lost.
    (worktree / ".claude" / "notes" / "agent-1.md").write_text("local note content")
    (worktree / ".claude" / "skills" / "agent-skill.md").write_text("local skill content")

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=False)

    notes_link = worktree / ".claude" / "notes"
    skills_link = worktree / ".claude" / "skills"
    assert notes_link.is_symlink()
    assert skills_link.is_symlink()
    assert (public / "notes" / "agent-1.md").read_text() == "local note content"
    assert (public / "skills" / "agent-skill.md").read_text() == "local skill content"


def test_publication_gate_on_rerun_preserves_existing_real_dir_and_drafts(tmp_path):
    """Re-running setup_shared_state with the gate on against an already-
    gated worktree must never touch an existing real notes/ dir -- an
    un-harvested agent draft (and the originally seeded content) survives
    fully intact."""
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    _seed_state_root(public)
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=True)
    notes_dir = worktree / ".claude" / "notes"
    draft = notes_dir / "draft.md"
    draft.write_text("agent draft, not yet harvested\n")

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=True)

    assert notes_dir.is_dir() and not notes_dir.is_symlink()
    assert draft.read_text() == "agent draft, not yet harvested\n"
    assert (notes_dir / "note.md").read_text() == (public / "notes" / "note.md").read_text()
