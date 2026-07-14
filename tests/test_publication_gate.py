"""Tests for the publication gate (config flag + notes.py plumbing).

Task 1: ``agents.publication_gate`` config flag (default False, dotlist
override). Task 2: ``coral.hub.notes.upsert_frontmatter`` and the
``format_notes_list`` status-token suffix. This file grows as later tasks
land the gate's verification logic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from coral.config import AgentConfig, CoralConfig, TaskConfig
from coral.hub.attempts import write_attempt
from coral.hub.notes import _parse_frontmatter, format_notes_list, list_notes, upsert_frontmatter
from coral.hub.publication import (
    Group,
    Verdict,
    group_notes,
    rank_groups,
    render_index,
    verify_note,
)
from coral.types import Attempt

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
