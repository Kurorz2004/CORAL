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


# --------------------------------------------------------------------------- #
# Bug 2 regression: housekeeping entries seed as per-file symlinks, not      #
# real per-agent copies (harvest never ingests them -- see notes._is_user_note)#
# --------------------------------------------------------------------------- #


def test_publication_gate_seeds_housekeeping_entries_as_symlinks_user_notes_as_copies(tmp_path):
    """``notes.md``, any ``_``-prefixed aggregate, and a top-level ``raw/``
    dir are consolidate-owned housekeeping the publication pass never
    harvests (``coral.hub.notes._is_user_note``) -- they must seed as
    per-entry symlinks into shared state, not real per-agent copies that
    would silently diverge and collide via last-writer-wins. Ordinary user
    notes still seed as real copies."""
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    _seed_state_root(public)
    (public / "notes" / "_connections.md").write_text("# Connections\nshared aggregate\n")
    (public / "notes" / "notes.md").write_text("legacy single-file notes\n")
    (public / "notes" / "raw").mkdir()
    (public / "notes" / "raw" / "capture.md").write_text("raw capture\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=True)

    notes_dir = worktree / ".claude" / "notes"
    assert notes_dir.is_dir() and not notes_dir.is_symlink()

    # User note: real copy.
    assert (notes_dir / "note.md").is_file() and not (notes_dir / "note.md").is_symlink()

    # Housekeeping: per-entry symlinks straight into shared state.
    assert (notes_dir / "_connections.md").is_symlink()
    assert (notes_dir / "_connections.md").resolve() == (public / "notes" / "_connections.md").resolve()
    assert (notes_dir / "notes.md").is_symlink()
    assert (notes_dir / "notes.md").resolve() == (public / "notes" / "notes.md").resolve()
    assert (notes_dir / "raw").is_symlink()
    assert (notes_dir / "raw").resolve() == (public / "notes" / "raw").resolve()


# --------------------------------------------------------------------------- #
# Task 9 — manager wiring (AgentManager._run_publication_pass)                #
# --------------------------------------------------------------------------- #


def _make_manager(
    tmp_path: Path,
    *,
    publication_gate: bool,
    knowledge: bool = True,
    islands_count: int = 1,
):
    """A real ``AgentManager`` (mirrors test_manager_reliability.py's
    ``test_monitor_loop_stall_watchdog_does_not_crash_multi_island`` pattern)
    with 2 agents, but no live subprocess -- ``paths``/``handles`` are set
    directly rather than going through ``start_all()``."""
    from coral.agent.manager import AgentManager
    from coral.workspace.project import ProjectPaths

    cfg = CoralConfig.from_dict(
        {
            "task": {"name": "t", "description": "d"},
            "agents": {
                "count": 2,
                "timeout": 1,
                "publication_gate": publication_gate,
                "knowledge": knowledge,
            },
            "islands": {"count": islands_count},
        }
    )
    mgr = AgentManager(cfg)
    coral_dir = tmp_path / ".coral"
    mgr.paths = ProjectPaths(
        results_dir=tmp_path,
        task_dir=tmp_path,
        run_dir=tmp_path,
        coral_dir=coral_dir,
        agents_dir=tmp_path / "agents",
        repo_dir=tmp_path / "repo",
    )
    return mgr, coral_dir


def _make_handle(agent_id: str, worktree_path: Path, log_path: Path):
    from coral.agent.runtime import AgentHandle

    worktree_path.mkdir(parents=True, exist_ok=True)
    return AgentHandle(agent_id=agent_id, process=None, worktree_path=worktree_path, log_path=log_path)


def test_run_publication_pass_gate_on_harvests_verifies_and_regenerates_views(tmp_path):
    """End-to-end wiring: a real scored attempt plus a note citing it, sitting
    as an agent-authored draft in one agent's served view, gets harvested
    into shared state, verified + stamped, and both agents' regenerated
    views carry the ranked note plus a generated index."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id, agent2_id = (s.agent_id for s in mgr.specs)

    (coral_dir / "public" / "notes").mkdir(parents=True)
    (coral_dir / "public" / "attempts").mkdir(parents=True)

    commit_hash = "a" * 40
    write_attempt(
        coral_dir,
        Attempt(
            commit_hash=commit_hash,
            agent_id=agent1_id,
            title="did a thing",
            score=0.42,
            status="improved",
            parent_hash=None,
            timestamp="2026-03-14T17:00:00-00:00",
        ),
    )

    agent1_worktree = tmp_path / "agents" / agent1_id
    agent2_worktree = tmp_path / "agents" / agent2_id
    mgr.handles = [
        _make_handle(agent1_id, agent1_worktree, tmp_path / "a1.log"),
        _make_handle(agent2_id, agent2_worktree, tmp_path / "a2.log"),
    ]
    for wt in (agent1_worktree, agent2_worktree):
        (wt / ".claude" / "notes").mkdir(parents=True)
        (wt / ".claude" / "skills").mkdir(parents=True)

    note_path = agent1_worktree / ".claude" / "notes" / "finding.md"
    note_path.write_text(
        "---\n"
        f"creator: {agent1_id}\n"
        "evidence:\n"
        f"  attempt: {commit_hash[:12]}\n"
        '  score: "0.4200"\n'
        "---\n\n# Finding\nA shared finding.\n"
    )

    mgr._run_publication_pass()

    shared_note = coral_dir / "public" / "notes" / "finding.md"
    assert shared_note.is_file()
    assert "coral_verified: true" in shared_note.read_text()

    for wt in (agent1_worktree, agent2_worktree):
        index_text = (wt / ".claude" / "notes" / "index.md").read_text()
        assert "Finding" in index_text
        assert "verified/high" in index_text


def test_run_publication_pass_gate_off_is_a_full_noop(tmp_path):
    """Gate off: the very first guard returns before touching disk at all --
    the agent's view is untouched.

    Extended (reviewer lock-in) to also confirm the control arm end-to-end
    at the MANAGER level, not just setup_shared_state in isolation (see
    test_publication_gate_off_notes_skills_stay_symlinks for that): the same
    kind of synthetic run this file's other manager-level tests build, but
    with publication_gate=False -- notes/skills come out of
    setup_shared_state as plain symlinks (the pre-gate behavior, never real
    per-agent dirs), and _run_publication_pass leaves shared state and those
    symlinks completely untouched."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=False)
    agent1_id = mgr.specs[0].agent_id
    worktree = tmp_path / "agents" / agent1_id
    mgr.handles = [_make_handle(agent1_id, worktree, tmp_path / "a1.log")]

    public = coral_dir / "public"
    _seed_state_root(public)
    setup_shared_state(worktree, coral_dir, ".claude", knowledge=True, publication_gate=False)

    shared = worktree / ".claude"
    notes_link = shared / "notes"
    skills_link = shared / "skills"
    assert notes_link.is_symlink()
    assert skills_link.is_symlink()
    note_text_before = (public / "notes" / "note.md").read_text()

    mgr._run_publication_pass()

    # Full no-op: still plain symlinks to the same shared targets, shared
    # content byte-identical, and no publication-gate machinery (manifests)
    # ever got created.
    assert notes_link.is_symlink()
    assert notes_link.resolve() == (public / "notes").resolve()
    assert skills_link.is_symlink()
    assert skills_link.resolve() == (public / "skills").resolve()
    assert (public / "notes" / "note.md").read_text() == note_text_before
    assert not (public / ".publication").exists()


def test_run_publication_pass_stabilizes_after_one_follow_up_pass(tmp_path, monkeypatch):
    """Change-detection stores the PRE-pass signature (the guard-time
    signature that triggered the run), not one recomputed after the pass
    body finishes (see _run_publication_pass's docstring / Bug 1 fix). A
    consequence: a pass's own writes (index.md, manifests, ...) make the
    very next tick's signature differ from that stored baseline, so exactly
    one follow-up pass runs right after any active pass. Once that
    follow-up's writes stop changing anything, the signature stabilizes and
    a third call short-circuits without re-entering the pass body.

    This covers the empty-notes case; see
    ``test_run_publication_pass_settles_after_one_follow_up_with_a_real_note``
    for the same settling behavior with a real user note in play (which also
    exercises the Bug 3 harvest-manifest-reconciliation fix -- without it,
    a real note never settles at all)."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id = mgr.specs[0].agent_id
    worktree = tmp_path / "agents" / agent1_id
    mgr.handles = [_make_handle(agent1_id, worktree, tmp_path / "a1.log")]
    (coral_dir / "public" / "notes").mkdir(parents=True)
    (coral_dir / "public" / "attempts").mkdir(parents=True)
    (worktree / ".claude" / "notes").mkdir(parents=True)
    (worktree / ".claude" / "skills").mkdir(parents=True)

    mgr._run_publication_pass()  # first call: runs the real (empty) pass
    signature_after_first_call = mgr._last_publication_signature
    assert signature_after_first_call is not None

    calls: list[int] = []
    monkeypatch.setattr(mgr, "_do_publication_pass", lambda: calls.append(1))

    mgr._run_publication_pass()  # second call: the first pass's own writes
    # (e.g. the view's generated index.md) changed the signature -> the
    # guard does NOT short-circuit; exactly one follow-up pass runs.
    assert calls == [1]
    signature_after_second_call = mgr._last_publication_signature
    assert signature_after_second_call != signature_after_first_call

    mgr._run_publication_pass()  # third call: the (stubbed, no-op) follow-up
    # changed nothing on disk -> now it genuinely short-circuits.
    assert calls == [1]
    assert mgr._last_publication_signature == signature_after_second_call


def test_run_publication_pass_settles_after_one_follow_up_with_a_real_note(tmp_path, monkeypatch):
    """Bug 3 regression (reviewer-reproduced hot loop, 14+ consecutive
    passes): once a real user note exists, harvest must record what it
    reconciled (:func:`coral.hub.publication._harvest_from_view`'s
    in-place manifest mutation, persisted via ``save_manifest`` before the
    same pass's regenerate step) or the freshly-stamped shared copy looks
    like a still-unsynced draft forever -- re-harvested every tick (wiping
    the stamp), re-stamped, mtimes advance, the pre-pass signature never
    stabilizes, and the full pass body runs on every monitor tick forever.

    With the fix: one active pass, exactly one cheap follow-up, then stable
    forever -- the stamp is never wiped or re-timestamped, the note lands
    in the agent's manifest, and the agent's own view ends up holding the
    stamped copy (not the pristine draft)."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id = mgr.specs[0].agent_id
    worktree = tmp_path / "agents" / agent1_id
    mgr.handles = [_make_handle(agent1_id, worktree, tmp_path / "a1.log")]
    (coral_dir / "public" / "notes").mkdir(parents=True)
    (coral_dir / "public" / "attempts").mkdir(parents=True)
    (worktree / ".claude" / "notes").mkdir(parents=True)
    (worktree / ".claude" / "skills").mkdir(parents=True)

    view_note = worktree / ".claude" / "notes" / "finding.md"
    view_note.write_text("---\ncreator: agent-1\n---\n\n# Finding\nA real, agent-authored note.\n")

    calls: list[int] = []
    real_do_pass = mgr._do_publication_pass

    def _counting_do_pass():
        calls.append(1)
        real_do_pass()

    monkeypatch.setattr(mgr, "_do_publication_pass", _counting_do_pass)

    for _ in range(5):
        mgr._run_publication_pass()

    # (a) exactly one active pass + one follow-up -- every tick after that
    # short-circuits at the signature guard, forever (not a hot loop).
    assert len(calls) == 2

    shared_note = coral_dir / "public" / "notes" / "finding.md"
    meta_after_settle, _ = _parse_frontmatter(shared_note.read_text())
    assert "coral_checked_at" in meta_after_settle
    checked_at_after_settle = meta_after_settle["coral_checked_at"]

    for _ in range(3):  # a few more ticks: must stay perfectly stable
        mgr._run_publication_pass()
    assert len(calls) == 2  # still no additional pass body invocations

    # (b) the stamp is never wiped or re-timestamped by a later tick.
    meta_still, _ = _parse_frontmatter(shared_note.read_text())
    assert meta_still["coral_checked_at"] == checked_at_after_settle

    # (c) the note landed in the agent's manifest.
    manifest = load_manifest(coral_dir / "public", agent1_id, kind="notes")
    assert "finding.md" in manifest

    # (d) the agent's own view copy ends up holding the stamped version,
    # not the pristine pre-stamp draft.
    view_text = view_note.read_text()
    assert "coral_checked_at" in view_text
    assert "coral_confidence" in view_text


def test_mid_pass_agent_write_is_harvested_on_the_next_tick(tmp_path, monkeypatch):
    """Bug 1 regression: an agent write that lands during the pass window --
    after this tick's guard signature was captured, but before the pass
    body finishes -- must not be folded into the stored (pre-pass)
    baseline. It's invisible to *this* tick's harvest (which already ran
    before the write landed), but it must not be masked forever: because
    the stored baseline is the PRE-pass signature, the next tick's disk
    state differs from it and the write is harvested then."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id = mgr.specs[0].agent_id
    worktree = tmp_path / "agents" / agent1_id
    mgr.handles = [_make_handle(agent1_id, worktree, tmp_path / "a1.log")]
    (coral_dir / "public" / "notes").mkdir(parents=True)
    (coral_dir / "public" / "attempts").mkdir(parents=True)
    (worktree / ".claude" / "notes").mkdir(parents=True)
    (worktree / ".claude" / "skills").mkdir(parents=True)

    mid_pass_note = worktree / ".claude" / "notes" / "mid-pass.md"
    real_generate_notes_view = generate_notes_view

    def _write_mid_pass_note_at_end(*args, **kwargs):
        result = real_generate_notes_view(*args, **kwargs)
        mid_pass_note.write_text(
            "---\ncreator: agent-1\n---\n\n# Mid-pass\nWritten during the pass body.\n"
        )
        return result

    monkeypatch.setattr("coral.agent.manager.generate_notes_view", _write_mid_pass_note_at_end)

    mgr._run_publication_pass()  # tick 1: writes mid_pass_note at the END of the pass body

    shared_mid_pass_note = coral_dir / "public" / "notes" / "mid-pass.md"
    assert mid_pass_note.exists()
    # Not harvested THIS tick -- it landed after this tick's harvest step ran.
    assert not shared_mid_pass_note.exists()

    monkeypatch.undo()  # restore the real generate_notes_view for tick 2

    mgr._run_publication_pass()  # tick 2 must not be short-circuited/masked

    assert shared_mid_pass_note.is_file()
    assert "Written during the pass body" in shared_mid_pass_note.read_text()


def test_run_publication_pass_swallows_exceptions(tmp_path, monkeypatch, caplog):
    """An exception raised deep in the pass body (here: view regeneration)
    must be logged, never propagate out of _run_publication_pass."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id = mgr.specs[0].agent_id
    worktree = tmp_path / "agents" / agent1_id
    mgr.handles = [_make_handle(agent1_id, worktree, tmp_path / "a1.log")]
    (coral_dir / "public" / "notes").mkdir(parents=True)
    (coral_dir / "public" / "attempts").mkdir(parents=True)
    (worktree / ".claude" / "notes").mkdir(parents=True)
    (worktree / ".claude" / "skills").mkdir(parents=True)

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("coral.agent.manager.generate_notes_view", _boom)

    with caplog.at_level(logging.ERROR):
        mgr._run_publication_pass()  # must not raise

    assert any("Publication gate pass failed" in record.message for record in caplog.records)


# --------------------------------------------------------------------------- #
# Bug 2 regression: full-pass end-to-end -- housekeeping stays a shared      #
# symlink and is never harvested, stamped, or pruned                        #
# --------------------------------------------------------------------------- #


def test_housekeeping_symlink_shared_across_agents_and_untouched_by_pass(tmp_path):
    """A housekeeping aggregate (e.g. ``_connections.md``) is seeded as a
    per-file symlink into shared state for every agent -- so an edit
    through one agent's view is immediately visible through another
    agent's view (same shared file, no pass required), and a full
    publication pass leaves it completely alone afterwards: not harvested,
    not stamped, not pruned, still a symlink in both views."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id, agent2_id = (s.agent_id for s in mgr.specs)

    public = coral_dir / "public"
    (public / "notes").mkdir(parents=True)
    (public / "attempts").mkdir(parents=True)
    (public / "skills").mkdir(parents=True)
    (public / "notes" / "_connections.md").write_text("# Connections\ninitial\n")

    agent1_worktree = tmp_path / "agents" / agent1_id
    agent2_worktree = tmp_path / "agents" / agent2_id
    for wt in (agent1_worktree, agent2_worktree):
        wt.mkdir(parents=True)
        setup_shared_state(wt, coral_dir, ".claude", knowledge=True, publication_gate=True)

    mgr.handles = [
        _make_handle(agent1_id, agent1_worktree, tmp_path / "a1.log"),
        _make_handle(agent2_id, agent2_worktree, tmp_path / "a2.log"),
    ]

    agent1_connections = agent1_worktree / ".claude" / "notes" / "_connections.md"
    agent2_connections = agent2_worktree / ".claude" / "notes" / "_connections.md"
    assert agent1_connections.is_symlink()
    assert agent2_connections.is_symlink()

    # Agent 1 appends through its own view.
    with agent1_connections.open("a") as f:
        f.write("agent-1's addition\n")

    # Same shared file -- agent 2's view sees the edit immediately, no pass
    # required, and the shared copy carries it too.
    assert agent2_connections.read_text() == agent1_connections.read_text()
    assert (public / "notes" / "_connections.md").read_text() == agent1_connections.read_text()
    assert "agent-1's addition" in agent2_connections.read_text()

    mgr._run_publication_pass()

    # Untouched by the pass: no coral_* stamp fields, not in either agent's
    # notes manifest, still a symlink in both views.
    final_content = (public / "notes" / "_connections.md").read_text()
    assert "coral_verified" not in final_content
    assert "coral_confidence" not in final_content
    assert "coral_checked_at" not in final_content
    assert agent1_connections.is_symlink()
    assert agent2_connections.is_symlink()

    manifest1 = load_manifest(public, agent1_id, kind="notes")
    manifest2 = load_manifest(public, agent2_id, kind="notes")
    assert "_connections.md" not in manifest1
    assert "_connections.md" not in manifest2


def test_raw_dir_and_notes_md_never_manifested_stamped_or_pruned(tmp_path):
    """A top-level ``raw/`` dir and the legacy ``notes.md`` file are
    consolidate-owned housekeeping, not user notes -- neither ever lands in
    a view manifest, gets stamped, or gets pruned by a publication pass.
    Both stay symlinks, consistent with the seeding rule, across a full
    pass that also processes a genuine user note normally."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id = mgr.specs[0].agent_id

    public = coral_dir / "public"
    (public / "notes").mkdir(parents=True)
    (public / "attempts").mkdir(parents=True)
    (public / "skills").mkdir(parents=True)
    (public / "notes" / "notes.md").write_text("legacy single-file notes\n")
    (public / "notes" / "raw").mkdir()
    (public / "notes" / "raw" / "capture.md").write_text("raw capture, never a user note\n")
    (public / "notes" / "user-note.md").write_text(
        "---\ncreator: agent-1\n---\n\n# Finding\nA real user note.\n"
    )

    agent1_worktree = tmp_path / "agents" / agent1_id
    agent1_worktree.mkdir(parents=True)
    setup_shared_state(agent1_worktree, coral_dir, ".claude", knowledge=True, publication_gate=True)

    mgr.handles = [_make_handle(agent1_id, agent1_worktree, tmp_path / "a1.log")]

    view_notes_dir = agent1_worktree / ".claude" / "notes"
    assert (view_notes_dir / "notes.md").is_symlink()
    assert (view_notes_dir / "raw").is_symlink()
    assert (view_notes_dir / "raw").resolve() == (public / "notes" / "raw").resolve()
    assert (view_notes_dir / "user-note.md").is_file()
    assert not (view_notes_dir / "user-note.md").is_symlink()

    mgr._run_publication_pass()

    manifest = load_manifest(public, agent1_id, kind="notes")
    assert "notes.md" not in manifest
    assert "raw" not in manifest
    assert not any(k.startswith("raw/") for k in manifest)

    # Still symlinks after the pass -- never rewritten or pruned.
    assert (view_notes_dir / "notes.md").is_symlink()
    assert (view_notes_dir / "raw").is_symlink()
    assert (public / "notes" / "notes.md").read_text() == "legacy single-file notes\n"
    assert (public / "notes" / "raw" / "capture.md").read_text() == "raw capture, never a user note\n"

    # Sanity check the pass actually ran and processed the real user note.
    index_text = (view_notes_dir / "index.md").read_text()
    assert "Finding" in index_text


# --------------------------------------------------------------------------- #
# Task 10 — consolidated end-to-end test + reviewer lock-ins                  #
# --------------------------------------------------------------------------- #


def test_publication_gate_end_to_end_report_scenario(tmp_path):
    """One synthetic single-island run, two agents, five notes -- reproduces
    every evidence pattern the Task 4 report calls out, driven through the
    real manager entrypoint (``_run_publication_pass``) rather than calling
    ``coral.hub.publication`` functions directly:

      A: real scored attempt cited by its own creator, quoted score matches
         -> verified/high, ``coral_verified: true``.
      B: same shape as A, authored by the OTHER agent, tags nearly identical
         to A's (Jaccard >= 0.5) but citing a DIFFERENT attempt -> grouped
         with A via Rule 2 (``group_notes``); same tier as A, so the more
         recent of the two (B) is the representative and A renders as its
         see-also subline.
      C: self-declared ``status: refuted`` with evidence that still checks
         out -> verified True, confidence low -- demoted to the tier directly
         above genuine failures (tier 3 of 4), never conflated with a
         mechanically-failed note.
      D: an evidence-free synthesis note (self-stamped ``status: confirmed`` /
         ``confidence: high`` in ITS OWN frontmatter, but no ``evidence``
         block for the framework to check) filed as an ordinary user note
         (``synthesis.md`` -- not ``_``-prefixed, so it's harvested/verified
         like any other note, unlike the housekeeping ``_``-prefixed
         aggregates) -> unverifiable/medium, renders ``[unverified]``.
      E: cites a real attempt but quotes a score that does NOT match the
         attempt's recorded score -> verified False, ranked strictly last,
         annotated ``[failed]`` in the index.
    """
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id, agent2_id = (s.agent_id for s in mgr.specs)

    (coral_dir / "public" / "notes").mkdir(parents=True)
    (coral_dir / "public" / "attempts").mkdir(parents=True)

    a_hash, b_hash, c_hash, e_hash = "a" * 40, "b" * 40, "c" * 40, "e" * 40
    write_attempt(
        coral_dir,
        Attempt(
            commit_hash=a_hash,
            agent_id=agent1_id,
            title="Clarke-Wright with swap",
            score=0.50,
            status="improved",
            parent_hash=None,
            timestamp="2026-03-10T00:00:00-00:00",
        ),
    )
    write_attempt(
        coral_dir,
        Attempt(
            commit_hash=b_hash,
            agent_id=agent2_id,
            title="Clarke-Wright with or-opt",
            score=0.65,
            status="improved",
            parent_hash=None,
            timestamp="2026-03-12T00:00:00-00:00",
        ),
    )
    write_attempt(
        coral_dir,
        Attempt(
            commit_hash=c_hash,
            agent_id=agent1_id,
            title="an approach that did not pan out",
            score=0.30,
            status="improved",
            parent_hash=None,
            timestamp="2026-03-08T00:00:00-00:00",
        ),
    )
    write_attempt(
        coral_dir,
        Attempt(
            commit_hash=e_hash,
            agent_id=agent1_id,
            title="mystery result",
            score=0.99,
            status="improved",
            parent_hash=None,
            timestamp="2026-03-13T00:00:00-00:00",
        ),
    )

    agent1_worktree = tmp_path / "agents" / agent1_id
    agent2_worktree = tmp_path / "agents" / agent2_id
    mgr.handles = [
        _make_handle(agent1_id, agent1_worktree, tmp_path / "a1.log"),
        _make_handle(agent2_id, agent2_worktree, tmp_path / "a2.log"),
    ]
    for wt in (agent1_worktree, agent2_worktree):
        (wt / ".claude" / "notes").mkdir(parents=True)
        (wt / ".claude" / "skills").mkdir(parents=True)

    # Note A -- drafted in agent1's own view.
    (agent1_worktree / ".claude" / "notes" / "note-a.md").write_text(
        "---\n"
        f"creator: {agent1_id}\n"
        "created: 2026-03-10T00:00:00-00:00\n"
        "tags: [cw, 2opt, relocate, swap]\n"
        "evidence:\n"
        f"  attempt: {a_hash[:12]}\n"
        '  score: "0.5000"\n'
        "---\n\n# Clarke-Wright with swap\nSwap-based local search on the CW savings tour.\n"
    )
    # Note B -- drafted in agent2's view: near-identical tags to A, cites a
    # DIFFERENT (also real, also matching) attempt.
    (agent2_worktree / ".claude" / "notes" / "note-b.md").write_text(
        "---\n"
        f"creator: {agent2_id}\n"
        "created: 2026-03-12T00:00:00-00:00\n"
        "tags: [cw, 2opt, relocate, or-opt]\n"
        "evidence:\n"
        f"  attempt: {b_hash[:12]}\n"
        '  score: "0.6500"\n'
        "---\n\n# Clarke-Wright with or-opt\nOr-opt local search on the CW savings tour.\n"
    )
    # Note C -- honestly self-refuted, but the cited evidence still checks out.
    (agent1_worktree / ".claude" / "notes" / "note-c.md").write_text(
        "---\n"
        f"creator: {agent1_id}\n"
        "created: 2026-03-08T00:00:00-00:00\n"
        "status: refuted\n"
        "evidence:\n"
        f"  attempt: {c_hash[:12]}\n"
        '  score: "0.3000"\n'
        "---\n\n# An approach that did not pan out\nDid not beat the baseline; keeping the record.\n"
    )
    # Note D -- a plain (not "_"-prefixed) synthesis note, self-stamped
    # confident in ITS OWN frontmatter but with nothing the framework can
    # mechanically check.
    (agent2_worktree / ".claude" / "notes" / "synthesis.md").write_text(
        "---\n"
        f"creator: {agent2_id}\n"
        "created: 2026-03-11T00:00:00-00:00\n"
        "status: confirmed\n"
        "confidence: high\n"
        "---\n\n# Synthesis of Clarke-Wright variants\nBoth swap and or-opt beat the baseline.\n"
    )
    # Note E -- cites a real attempt, but the quoted score is wrong.
    (agent1_worktree / ".claude" / "notes" / "note-e.md").write_text(
        "---\n"
        f"creator: {agent1_id}\n"
        "created: 2026-03-13T00:00:00-00:00\n"
        "evidence:\n"
        f"  attempt: {e_hash[:12]}\n"
        '  score: "0.1000"\n'
        "---\n\n# Wrong score claim\nQuoted number does not match the attempt store.\n"
    )

    mgr._run_publication_pass()

    view1 = agent1_worktree / ".claude" / "notes"
    view2 = agent2_worktree / ".claude" / "notes"
    note_names = ("note-a.md", "note-b.md", "note-c.md", "synthesis.md", "note-e.md")

    # (1) Both agents' views hold every stamped note plus a generated index.
    for view in (view1, view2):
        assert (view / "index.md").is_file()
        for name in note_names:
            assert (view / name).is_file(), f"{name} missing from {view}"

    idx1 = (view1 / "index.md").read_text()
    idx2 = (view2 / "index.md").read_text()
    assert idx1 == idx2  # both regenerated from the same shared/ranked state

    # (2) index order: verified/high tier (B, the A/B group rep) first, then
    # unverifiable (D), then refuted (C), then failed (E) last.
    pos_b = idx1.index("Clarke-Wright with or-opt")
    pos_a_seealso = idx1.index("Clarke-Wright with swap")
    pos_d = idx1.index("Synthesis of Clarke-Wright variants")
    pos_c = idx1.index("An approach that did not pan out")
    pos_e = idx1.index("Wrong score claim")
    assert pos_b < pos_a_seealso < pos_d < pos_c < pos_e

    assert "[verified/high]" in idx1
    assert "[unverified]" in idx1
    assert "[refuted]" in idx1
    assert "[failed]" in idx1

    # (3) The A/B group renders exactly one representative header (B) plus
    # one see-also subline (A) -- not two independent top-level entries.
    assert idx1.count("Clarke-Wright with or-opt") == 1
    assert idx1.count("Clarke-Wright with swap") == 1
    seealso_lines = [ln for ln in idx1.splitlines() if ln.strip().startswith("- see also:")]
    assert len(seealso_lines) == 1
    assert "Clarke-Wright with swap" in seealso_lines[0]
    assert "(note-a.md)" in seealso_lines[0]

    # (4) Shared copies carry the correct coral_* fields.
    shared_notes = coral_dir / "public" / "notes"
    meta_a, _ = _parse_frontmatter((shared_notes / "note-a.md").read_text())
    assert meta_a["coral_verified"] is True
    assert meta_a["coral_confidence"] == "high"

    meta_b, _ = _parse_frontmatter((shared_notes / "note-b.md").read_text())
    assert meta_b["coral_verified"] is True
    assert meta_b["coral_confidence"] == "high"

    meta_c, _ = _parse_frontmatter((shared_notes / "note-c.md").read_text())
    assert meta_c["coral_verified"] is True
    assert meta_c["coral_confidence"] == "low"

    meta_d, _ = _parse_frontmatter((shared_notes / "synthesis.md").read_text())
    assert meta_d.get("coral_verified") is None  # absent/null -- see _coral_verified_value
    assert meta_d["coral_confidence"] == "medium"

    meta_e, _ = _parse_frontmatter((shared_notes / "note-e.md").read_text())
    assert meta_e["coral_verified"] is False
    assert meta_e["coral_confidence"] == "low"

    # D's absent-verified/medium-confidence combination is exactly what
    # coral.hub.notes._publication_status_token renders as "[unverified]" in
    # the list_notes()/format_notes_list() view too (a separate vocabulary
    # from render_index's tier labels checked above -- see publication.py's
    # _status_label docstring for why they deliberately differ).
    formatted = format_notes_list(list_notes(coral_dir))
    d_line = next(ln for ln in formatted.splitlines() if "Synthesis of Clarke-Wright variants" in ln)
    assert d_line.endswith("[unverified]")

    # (5) No tmp debris anywhere in the run dir, and a further pass changes
    # nothing (settle) -- content, not just the manager's short-circuit
    # guard, since one active pass always triggers exactly one cheap
    # follow-up (see _run_publication_pass's docstring).
    assert list(tmp_path.rglob("*.tmp")) == []

    checked_at_a = meta_a["coral_checked_at"]

    mgr._run_publication_pass()  # the follow-up pass triggered by pass 1's own writes
    assert (view1 / "index.md").read_text() == idx1
    meta_a_after_followup, _ = _parse_frontmatter((shared_notes / "note-a.md").read_text())
    assert meta_a_after_followup["coral_checked_at"] == checked_at_a

    mgr._run_publication_pass()  # now genuinely stable
    assert (view1 / "index.md").read_text() == idx1
    meta_a_after_third, _ = _parse_frontmatter((shared_notes / "note-a.md").read_text())
    assert meta_a_after_third["coral_checked_at"] == checked_at_a

    assert list(tmp_path.rglob("*.tmp")) == []


def test_mid_pass_view_edit_during_stamp_survives_and_is_harvested_next_tick(tmp_path, monkeypatch):
    """Reviewer lock-in: a genuine agent edit landing in the SERVED VIEW copy
    of a note, in the window between harvest (step 1) and regenerate (step
    4) -- here injected right after ``stamp_verdicts`` (step 2) runs, via
    monkeypatch -- must survive that pass's regenerate untouched (the
    three-way clobber guard in ``_mirror_into_view`` leaves a view file alone
    once its on-disk hash diverges from both the manifest's prior hash and
    the freshly-computed target hash), the manifest must still carry the
    PRE-edit hash (neither the edit's hash nor the unwritten target's), and
    the very next pass's harvest must pick the edit up as a fresh draft."""
    mgr, coral_dir = _make_manager(tmp_path, publication_gate=True)
    agent1_id = mgr.specs[0].agent_id
    worktree = tmp_path / "agents" / agent1_id
    mgr.handles = [_make_handle(agent1_id, worktree, tmp_path / "a1.log")]
    (coral_dir / "public" / "notes").mkdir(parents=True)
    (coral_dir / "public" / "attempts").mkdir(parents=True)
    (worktree / ".claude" / "notes").mkdir(parents=True)
    (worktree / ".claude" / "skills").mkdir(parents=True)

    view_note = worktree / ".claude" / "notes" / "finding.md"
    view_note.write_text("---\ncreator: agent-1\n---\n\n# Finding\nOriginal agent-authored note.\n")

    mgr._run_publication_pass()  # tick 1: establishes the framework-owned baseline

    public = coral_dir / "public"
    baseline_manifest = load_manifest(public, agent1_id, kind="notes")
    baseline_hash = baseline_manifest["finding.md"]

    real_stamp_verdicts = stamp_verdicts

    def _stamp_then_inject_mid_pass_edit(*args, **kwargs):
        result = real_stamp_verdicts(*args, **kwargs)
        # Simulate a genuine agent edit landing in the served VIEW copy,
        # after this tick's harvest already ran but before regenerate --
        # exactly the clobber window _mirror_into_view's guard exists for.
        view_note.write_text(
            "---\ncreator: agent-1\n---\n\n# Finding\nEDITED mid-pass, between harvest and regenerate.\n"
        )
        return result

    monkeypatch.setattr("coral.agent.manager.stamp_verdicts", _stamp_then_inject_mid_pass_edit)

    mgr._run_publication_pass()  # tick 2: the mid-pass edit lands during this tick's body

    # The edit survives the regenerate step untouched.
    assert "EDITED mid-pass" in view_note.read_text()

    # The manifest still holds the PRE-edit hash -- neither the edit's hash
    # nor the (unwritten) freshly-regenerated target hash.
    manifest_after = load_manifest(public, agent1_id, kind="notes")
    assert manifest_after["finding.md"] == baseline_hash

    monkeypatch.undo()

    mgr._run_publication_pass()  # tick 3: harvests the edit as a fresh draft

    shared_note = public / "notes" / "finding.md"
    assert "EDITED mid-pass" in shared_note.read_text()
