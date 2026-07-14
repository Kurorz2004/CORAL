"""Tests for the LLM note consolidation core: primitives (prompt/parse/
group-id/cache) and the :func:`run_consolidation_pass` orchestrator in
``coral.hub.consolidation``.

A real LLM is never invoked here -- every orchestrator test injects a plain
lambda/closure as ``llm_call``, and the autouse ``_forbid_real_llm_call``
fixture monkeypatches :func:`coral.hub.consolidation.default_llm_call` to
raise, so any accidental code path reaching for the real thing fails loudly.

Fixture helpers (``_make_attempt`` / ``_write_note_file`` / ``_note_and_meta``
/ ``_public_dirs``) mirror ``tests/test_gate_consolidation.py`` (itself
mirroring ``tests/test_publication_gate.py``) so the suites read the same
way; kept local since this file must not depend on their internals shifting.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coral.hub.attempts import write_attempt
from coral.hub.consolidation import (
    CONSOLIDATOR_CREATOR,
    ConsolidationMember,
    build_consolidation_prompt,
    group_id_for,
    load_consolidation_cache,
    parse_consolidation_output,
    run_consolidation_pass,
    save_consolidation_cache,
)
from coral.hub.notes import _parse_frontmatter
from coral.hub.publication import Group, _sha256_file
from coral.types import Attempt

# --------------------------------------------------------------------------- #
# Fixture helpers (mirrors tests/test_gate_consolidation.py)                  #
# --------------------------------------------------------------------------- #

_FULL_HASH = "7b1e4d001122334455667788990011223344aabb"
_SHORT_HASH = _FULL_HASH[:12]
_FULL_HASH_2 = "9c2f5e112233445566778899001122334455bbcc"
_SHORT_HASH_2 = _FULL_HASH_2[:12]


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


def _write_note(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _write_note_file(path: Path, frontmatter: str, body: str = "# Title\nBody text.\n") -> Path:
    _write_note(path, f"---\n{frontmatter}\n---\n\n{body}")
    return path


def _note_and_meta(path: Path) -> tuple[Path, dict]:
    meta, _ = _parse_frontmatter(path.read_text())
    return path, meta


def _public_dirs(tmp_path: Path) -> tuple[Path, Path]:
    public_root = tmp_path / "public"
    shared_notes_dir = public_root / "notes"
    shared_notes_dir.mkdir(parents=True)
    return public_root, shared_notes_dir


@pytest.fixture(autouse=True)
def _forbid_real_llm_call(monkeypatch):
    """Safety net: nothing in this suite may ever reach the real LLM call."""

    def _boom(*args, **kwargs):
        raise AssertionError("default_llm_call must never be invoked by tests")

    monkeypatch.setattr("coral.hub.consolidation.default_llm_call", _boom)


# --------------------------------------------------------------------------- #
# parse_consolidation_output()                                                #
# --------------------------------------------------------------------------- #


def test_parse_happy_path():
    text = (
        "TITLE: Merged finding on tiling\n"
        "ATTEMPTS:\n"
        f"- {_SHORT_HASH}: 0.42\n"
        f"- {_SHORT_HASH_2}: 0.55\n"
        "BODY:\n"
        "Combined synthesis of both notes.\n"
    )
    parsed = parse_consolidation_output(text)
    assert parsed is not None
    title, attempts, body = parsed
    assert title == "Merged finding on tiling"
    assert attempts == [(_SHORT_HASH, 0.42), (_SHORT_HASH_2, 0.55)]
    assert body == "Combined synthesis of both notes."


def test_parse_missing_title_marker_is_none():
    text = "ATTEMPTS:\n- h: 0.1\nBODY:\nSome body.\n"
    assert parse_consolidation_output(text) is None


def test_parse_missing_attempts_marker_is_none():
    text = "TITLE: X\nBODY:\nSome body.\n"
    assert parse_consolidation_output(text) is None


def test_parse_missing_body_marker_is_none():
    text = "TITLE: X\nATTEMPTS:\n- h: 0.1\n"
    assert parse_consolidation_output(text) is None


def test_parse_empty_title_is_none():
    text = "TITLE:   \nATTEMPTS:\n- h: 0.1\nBODY:\nSome body.\n"
    assert parse_consolidation_output(text) is None


def test_parse_zero_attempts_is_none():
    text = "TITLE: X\nATTEMPTS:\nBODY:\nSome body.\n"
    assert parse_consolidation_output(text) is None


def test_parse_non_numeric_score_is_none():
    text = "TITLE: X\nATTEMPTS:\n- h: not-a-number\nBODY:\nSome body.\n"
    assert parse_consolidation_output(text) is None


def test_parse_empty_body_is_none():
    text = "TITLE: X\nATTEMPTS:\n- h: 0.1\nBODY:\n   \n"
    assert parse_consolidation_output(text) is None


def test_parse_code_fenced_output_tolerated():
    text = (
        "```markdown\n"
        "TITLE: Fenced\n"
        "ATTEMPTS:\n"
        "- h1: 0.9\n"
        "BODY:\n"
        "Fenced body text.\n"
        "```"
    )
    parsed = parse_consolidation_output(text)
    assert parsed is not None
    title, attempts, body = parsed
    assert title == "Fenced"
    assert attempts == [("h1", 0.9)]
    assert body == "Fenced body text."


def test_parse_leading_frontmatter_fence_stripped_from_body():
    text = (
        "TITLE: X\n"
        "ATTEMPTS:\n"
        "- h: 0.1\n"
        "BODY:\n"
        "---\n"
        "creator: rogue\n"
        "---\n"
        "Actual synthesis content.\n"
    )
    parsed = parse_consolidation_output(text)
    assert parsed is not None
    _, _, body = parsed
    assert body == "Actual synthesis content."
    assert "creator" not in body


def test_parse_tolerates_leading_trailing_whitespace():
    text = "\n\n  TITLE: X\nATTEMPTS:\n- h: 0.1\nBODY:\nBody.\n\n\n  "
    parsed = parse_consolidation_output(text)
    assert parsed is not None
    title, attempts, body = parsed
    assert title == "X"
    assert attempts == [("h", 0.1)]
    assert body == "Body."


def test_parse_empty_string_is_none():
    assert parse_consolidation_output("") is None
    assert parse_consolidation_output("   \n  ") is None


# --------------------------------------------------------------------------- #
# build_consolidation_prompt()                                                #
# --------------------------------------------------------------------------- #


def test_prompt_contains_every_member_relpath_hash_tag_and_contract_markers():
    members = [
        ConsolidationMember(
            relpath="a.md",
            hashes=frozenset({"hash1"}),
            tags=frozenset({"tiling"}),
            text="# A\nBody A.",
        ),
        ConsolidationMember(
            relpath="sub/b.md",
            hashes=frozenset({"hash2", "hash3"}),
            tags=frozenset({"tiling", "matmul"}),
            text="# B\nBody B.",
        ),
    ]

    prompt = build_consolidation_prompt(members)

    for expected in ("a.md", "sub/b.md", "hash1", "hash2", "hash3", "tiling", "matmul"):
        assert expected in prompt
    assert "TITLE:" in prompt
    assert "ATTEMPTS:" in prompt
    assert "BODY:" in prompt


# --------------------------------------------------------------------------- #
# group_id_for()                                                              #
# --------------------------------------------------------------------------- #


def test_group_id_for_deterministic_and_order_independent():
    a = group_id_for(["h1", "h2", "h3"])
    b = group_id_for(["h3", "h1", "h2"])
    assert a == b
    assert len(a) == 16


def test_group_id_for_differs_for_different_members():
    assert group_id_for(["h1", "h2"]) != group_id_for(["h1", "h3"])


# --------------------------------------------------------------------------- #
# load/save_consolidation_cache()                                             #
# --------------------------------------------------------------------------- #


def test_cache_round_trip(tmp_path):
    public_root = tmp_path / "public"
    cache = {
        "abc123": {
            "status": "consolidated",
            "member_hashes": ["h1"],
            "member_relpaths": ["a.md"],
            "note": "consolidated-abc123.md",
            "at": "2026-01-01T00:00:00+00:00",
        }
    }

    save_consolidation_cache(public_root, cache)
    loaded = load_consolidation_cache(public_root)

    assert loaded == cache


def test_cache_load_missing_returns_empty(tmp_path):
    assert load_consolidation_cache(tmp_path / "public") == {}


def test_cache_save_is_atomic_no_tmp_files_left(tmp_path):
    public_root = tmp_path / "public"
    save_consolidation_cache(
        public_root,
        {"a": {"status": "failed", "member_hashes": [], "member_relpaths": [], "note": None, "at": "x"}},
    )

    cache_dir = public_root / ".publication"
    assert list(cache_dir.glob("*.tmp")) == []
    assert (cache_dir / "consolidations.json").exists()


def test_cache_skip_write_when_unchanged(tmp_path):
    public_root = tmp_path / "public"
    cache = {"a": {"status": "failed", "member_hashes": [], "member_relpaths": [], "note": None, "at": "x"}}
    save_consolidation_cache(public_root, cache)
    path = public_root / ".publication" / "consolidations.json"
    mtime_before = path.stat().st_mtime_ns

    save_consolidation_cache(public_root, dict(cache))  # same content, fresh dict object

    mtime_after = path.stat().st_mtime_ns
    assert mtime_before == mtime_after


# --------------------------------------------------------------------------- #
# run_consolidation_pass()                                                    #
# --------------------------------------------------------------------------- #


def test_orchestrator_happy_path_consolidates_and_archives(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    write_attempt(tmp_path, _make_attempt(_FULL_HASH_2, agent="island-0-agent-2", score=0.55))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: island-0-agent-1\ncreated: 2026-03-10T00:00:00-00:00\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: island-0-agent-2\ncreated: 2026-03-11T00:00:00-00:00\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime(2026, 3, 11, tzinfo=UTC))

    llm_output = (
        "TITLE: Combined finding\n"
        "ATTEMPTS:\n"
        f"- {_FULL_HASH}: 0.42\n"
        f"- {_FULL_HASH_2}: 0.55\n"
        "BODY:\n"
        "Both notes agree the change improves score.\n"
    )
    calls: list[str] = []

    def fake_llm(prompt: str) -> str:
        calls.append(prompt)
        return llm_output

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=fake_llm, public_root=public_root
    )

    assert result is True
    assert len(calls) == 1

    consolidated_files = list(shared_notes_dir.glob("consolidated-*.md"))
    assert len(consolidated_files) == 1
    note_text = consolidated_files[0].read_text()
    meta, body_text = _parse_frontmatter(note_text)
    assert meta["creator"] == CONSOLIDATOR_CREATOR
    assert sorted(meta["consolidates"]) == ["a.md", "b.md"]
    assert "Combined finding" in note_text
    assert "Both notes agree the change improves score." in body_text

    assert not a.exists()
    assert not b.exists()

    archive_dirs = list((public_root / "note_archive").iterdir())
    assert len(archive_dirs) == 1
    archived_files = sorted(p.name for p in archive_dirs[0].iterdir())
    assert archived_files == ["a.md", "b.md"]

    cache = load_consolidation_cache(public_root)
    assert len(cache) == 1
    entry = next(iter(cache.values()))
    assert entry["status"] == "consolidated"
    assert entry["note"] == consolidated_files[0].name


def test_orchestrator_wrong_score_records_failure_and_leaves_originals(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    write_attempt(tmp_path, _make_attempt(_FULL_HASH_2, agent="island-0-agent-2", score=0.55))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: island-0-agent-2\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    llm_output = (
        "TITLE: Combined finding\n"
        "ATTEMPTS:\n"
        f"- {_FULL_HASH}: 0.42\n"
        f"- {_FULL_HASH_2}: 0.99\n"  # wrong -- real score is 0.55
        "BODY:\n"
        "Body text.\n"
    )

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=lambda p: llm_output, public_root=public_root
    )

    assert result is False
    assert a.exists()
    assert b.exists()
    assert list(shared_notes_dir.glob("consolidated-*.md")) == []

    cache = load_consolidation_cache(public_root)
    assert len(cache) == 1
    entry = next(iter(cache.values()))
    assert entry["status"] == "failed"
    assert entry["note"] is None


def test_orchestrator_llm_exception_records_failure(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    write_attempt(tmp_path, _make_attempt(_FULL_HASH_2, agent="island-0-agent-2", score=0.55))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: island-0-agent-2\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    def boom(prompt: str) -> str:
        raise RuntimeError("LLM unavailable")

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=boom, public_root=public_root
    )

    assert result is False
    assert a.exists()
    assert b.exists()
    cache = load_consolidation_cache(public_root)
    assert next(iter(cache.values()))["status"] == "failed"


def test_orchestrator_parse_failure_records_failure(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    write_attempt(tmp_path, _make_attempt(_FULL_HASH_2, agent="island-0-agent-2", score=0.55))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: island-0-agent-2\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    result = run_consolidation_pass(
        shared_notes_dir,
        tmp_path,
        [group],
        llm_call=lambda p: "this is not the contract at all",
        public_root=public_root,
    )

    assert result is False
    assert a.exists()
    assert b.exists()
    cache = load_consolidation_cache(public_root)
    assert next(iter(cache.values()))["status"] == "failed"


def test_orchestrator_missing_cited_hash_records_failure(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    write_attempt(tmp_path, _make_attempt(_FULL_HASH_2, agent="island-0-agent-2", score=0.55))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: island-0-agent-2\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    # Only cites one of the two expected hashes -- missing the other.
    llm_output = f"TITLE: X\nATTEMPTS:\n- {_FULL_HASH}: 0.42\nBODY:\nBody.\n"

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=lambda p: llm_output, public_root=public_root
    )

    assert result is False
    assert a.exists()
    assert b.exists()
    assert list(shared_notes_dir.glob("consolidated-*.md")) == []
    cache = load_consolidation_cache(public_root)
    assert next(iter(cache.values()))["status"] == "failed"


def test_orchestrator_extra_cited_hash_records_failure(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    # Both members cite the SAME single hash -- expected set is size 1.
    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    # Cites the expected hash PLUS an extra one nobody asked for.
    llm_output = (
        f"TITLE: X\nATTEMPTS:\n- {_FULL_HASH}: 0.42\n- {_FULL_HASH_2}: 0.99\nBODY:\nBody.\n"
    )

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=lambda p: llm_output, public_root=public_root
    )

    assert result is False
    assert a.exists()
    assert b.exists()
    cache = load_consolidation_cache(public_root)
    assert next(iter(cache.values()))["status"] == "failed"


def test_orchestrator_cache_hit_skips_llm_call(tmp_path):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    write_attempt(tmp_path, _make_attempt(_FULL_HASH_2, agent="island-0-agent-2", score=0.55))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: island-0-agent-2\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    content_hashes = [_sha256_file(a), _sha256_file(b)]
    group_id = group_id_for(content_hashes)
    save_consolidation_cache(
        public_root,
        {
            group_id: {
                "status": "consolidated",
                "member_hashes": sorted(content_hashes),
                "member_relpaths": ["a.md", "b.md"],
                "note": "consolidated-already-done.md",
                "at": "2026-01-01T00:00:00+00:00",
            }
        },
    )

    calls: list[str] = []

    def fake_llm(prompt: str) -> str:
        calls.append(prompt)
        return "should not be used"

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=fake_llm, public_root=public_root
    )

    assert calls == []
    assert result is False  # nothing NEWLY consolidated this call
    # Cache-hit groups are skipped entirely -- originals untouched.
    assert a.exists()
    assert b.exists()


def test_orchestrator_empty_expected_set_skipped_without_cache_entry(tmp_path):
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    # Neither note cites any evidence -- nothing checkable to consolidate.
    a = _write_note_file(shared_notes_dir / "a.md", "creator: agent-1\ntags: [x]\n", body="# A\nBody.\n")
    b = _write_note_file(shared_notes_dir / "b.md", "creator: agent-2\ntags: [x]\n", body="# B\nBody.\n")
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    calls: list[str] = []

    def fake_llm(prompt: str) -> str:
        calls.append(prompt)
        return "unused"

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=fake_llm, public_root=public_root
    )

    assert result is False
    assert calls == []
    assert load_consolidation_cache(public_root) == {}
    assert a.exists()
    assert b.exists()


def test_orchestrator_archive_failure_rolls_back_and_preserves_other_group_cache(tmp_path, monkeypatch):
    # Two members' worth of attempts, shared by both groups below.
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    write_attempt(tmp_path, _make_attempt(_FULL_HASH_2, agent="island-0-agent-2", score=0.55))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    # Group 1: consolidates cleanly and is processed FIRST.
    ok_a = _write_note_file(
        shared_notes_dir / "ok_a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# OK A\nFinding A.\n",
    )
    ok_b = _write_note_file(
        shared_notes_dir / "ok_b.md",
        f"creator: island-0-agent-2\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# OK B\nFinding B.\n",
    )
    ok_group = Group(representative=ok_b, see_also=[ok_a], recency=datetime.now(UTC))
    ok_llm_output = (
        "TITLE: OK combined\n"
        "ATTEMPTS:\n"
        f"- {_FULL_HASH}: 0.42\n"
        f"- {_FULL_HASH_2}: 0.55\n"
        "BODY:\n"
        "Both notes agree.\n"
    )

    # Group 2: same shape, processed SECOND -- its archive step fails on its
    # second member.
    bad_a = _write_note_file(
        shared_notes_dir / "bad_a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# BAD A\nFinding A2.\n",
    )
    bad_b = _write_note_file(
        shared_notes_dir / "bad_b.md",
        f"creator: island-0-agent-2\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# BAD B\nFinding B2.\n",
    )
    bad_group = Group(representative=bad_a, see_also=[bad_b], recency=datetime.now(UTC))
    bad_llm_output = (
        "TITLE: BAD combined\n"
        "ATTEMPTS:\n"
        f"- {_FULL_HASH}: 0.42\n"
        f"- {_FULL_HASH_2}: 0.55\n"
        "BODY:\n"
        "Both notes agree.\n"
    )

    def fake_llm(prompt: str) -> str:
        if "bad_a.md" in prompt or "bad_b.md" in prompt:
            return bad_llm_output
        return ok_llm_output

    real_replace = os.replace

    def failing_replace(src, dst, *args, **kwargs):
        # Fail moving bad_b.md into note_archive/ specifically -- the
        # SECOND member of bad_group (representative=bad_a is archived
        # first, then bad_b fails). Every other os.replace call (including
        # bad_a's own archive move, the rollback move back, the OK group's
        # archive/publish, and the final cache write) goes through for real.
        if Path(src).name == "bad_b.md" and "note_archive" in str(dst):
            raise OSError("simulated cross-device failure")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing_replace)

    result = run_consolidation_pass(
        shared_notes_dir,
        tmp_path,
        [ok_group, bad_group],
        llm_call=fake_llm,
        public_root=public_root,
    )

    # Does not raise (implicit -- reaching here at all proves it) and DOES
    # report a consolidation happened, because ok_group succeeded.
    assert result is True

    # bad_group: rolled back -- both originals back in shared_notes_dir,
    # nothing published, nothing left in note_archive for this group.
    assert bad_a.exists()
    assert bad_b.exists()
    consolidated_files = {p.name for p in shared_notes_dir.glob("consolidated-*.md")}
    assert len(consolidated_files) == 1  # only ok_group's

    cache = load_consolidation_cache(public_root)
    assert len(cache) == 2

    statuses = {entry["status"] for entry in cache.values()}
    assert statuses == {"consolidated", "failed"}
    failed_entries = [e for e in cache.values() if e["status"] == "failed"]
    assert failed_entries[0]["member_relpaths"] == ["bad_a.md", "bad_b.md"]
    assert failed_entries[0]["note"] is None

    # ok_group's cache entry -- processed BEFORE the failing group -- is
    # still present and correct after the whole call.
    consolidated_entries = [e for e in cache.values() if e["status"] == "consolidated"]
    assert consolidated_entries[0]["member_relpaths"] == ["ok_a.md", "ok_b.md"]
    assert consolidated_entries[0]["note"] in consolidated_files


def test_orchestrator_final_publish_failure_rolls_back_archived_members(tmp_path, monkeypatch):
    # The archive moves succeed for both members; only the final rename of
    # the temp note to consolidated-<group_id>.md fails.
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, agent="island-0-agent-1", score=0.42))
    write_attempt(tmp_path, _make_attempt(_FULL_HASH_2, agent="island-0-agent-2", score=0.55))
    public_root, shared_notes_dir = _public_dirs(tmp_path)

    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: island-0-agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: island-0-agent-2\nevidence:\n  attempt: {_SHORT_HASH_2}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    llm_output = (
        "TITLE: Combined finding\n"
        "ATTEMPTS:\n"
        f"- {_FULL_HASH}: 0.42\n"
        f"- {_FULL_HASH_2}: 0.55\n"
        "BODY:\n"
        "Both notes agree the change improves score.\n"
    )

    real_replace = os.replace

    def failing_replace(src, dst, *args, **kwargs):
        # Fail ONLY the final publish rename: src is a mkstemp-named temp
        # file (".consolidated-<group_id>....md.tmp") and dst is the final
        # "consolidated-<group_id>.md" name -- both archive moves (member ->
        # note_archive/) go through for real.
        if Path(dst).name.startswith("consolidated-") and not Path(dst).name.endswith(".tmp"):
            raise OSError("simulated failure publishing the consolidated note")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing_replace)

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=lambda p: llm_output, public_root=public_root
    )

    assert result is False
    # Rolled back: both originals restored to shared_notes_dir.
    assert a.exists()
    assert b.exists()
    # No files left archived (the now-empty note_archive/<group_id>/ dir may
    # still exist -- rollback isn't required to remove it), nothing published.
    assert [p for p in (public_root / "note_archive").rglob("*") if p.is_file()] == []
    assert list(shared_notes_dir.glob("consolidated-*.md")) == []

    cache = load_consolidation_cache(public_root)
    assert len(cache) == 1
    entry = next(iter(cache.values()))
    assert entry["status"] == "failed"
    assert entry["note"] is None


def test_orchestrator_unreadable_member_skips_group_silently(tmp_path, monkeypatch):
    public_root, shared_notes_dir = _public_dirs(tmp_path)
    a = _write_note_file(shared_notes_dir / "a.md", "creator: agent-1\n", body="# A\nBody.\n")
    b = _write_note_file(shared_notes_dir / "b.md", "creator: agent-2\n", body="# B\nBody.\n")
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    monkeypatch.setattr("coral.hub.consolidation._sha256_file", lambda path: None)

    calls: list[str] = []

    def fake_llm(prompt: str) -> str:
        calls.append(prompt)
        return "unused"

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=fake_llm, public_root=public_root
    )

    assert result is False
    assert calls == []
    assert load_consolidation_cache(public_root) == {}
    assert a.exists()
    assert b.exists()


def test_orchestrator_member_read_text_oserror_skips_group(tmp_path, monkeypatch):
    write_attempt(tmp_path, _make_attempt(_FULL_HASH, score=0.42))
    public_root, shared_notes_dir = _public_dirs(tmp_path)
    a = _write_note_file(
        shared_notes_dir / "a.md",
        f"creator: agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# A\nFinding A.\n",
    )
    b = _write_note_file(
        shared_notes_dir / "b.md",
        f"creator: agent-1\nevidence:\n  attempt: {_SHORT_HASH}\n",
        body="# B\nFinding B.\n",
    )
    group = Group(representative=b, see_also=[a], recency=datetime.now(UTC))

    real_read_text = Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if self == b:
            raise OSError("simulated unreadable member")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    calls: list[str] = []

    def fake_llm(prompt: str) -> str:
        calls.append(prompt)
        return "unused"

    result = run_consolidation_pass(
        shared_notes_dir, tmp_path, [group], llm_call=fake_llm, public_root=public_root
    )

    assert result is False
    assert calls == []
    assert load_consolidation_cache(public_root) == {}
    assert a.exists()
    assert b.exists()


# --------------------------------------------------------------------------- #
# _extract_text_from_stream (the routed-alias empty-result workaround)        #
# --------------------------------------------------------------------------- #

from coral.hub import consolidation  # noqa: E402


def test_extract_text_from_stream_collects_text_despite_empty_result():
    """Routed aliases can emit text + thinking blocks yet an empty result field."""
    stream = "\n".join(
        [
            '{"type": "system", "subtype": "init"}',
            '{"type": "assistant", "message": {"content": '
            '[{"type": "text", "text": "TITLE: merged"}]}}',
            '{"type": "assistant", "message": {"content": '
            '[{"type": "thinking", "thinking": "..."}]}}',
            '{"type": "assistant", "message": {"content": '
            '[{"type": "redacted_thinking", "data": "xyz"}]}}',
            '{"type": "result", "subtype": "success", "result": ""}',
            "not json at all",
        ]
    )
    assert consolidation._extract_text_from_stream(stream) == "TITLE: merged"


def test_extract_text_from_stream_falls_back_to_result_field():
    stream = "\n".join(
        [
            '{"type": "assistant", "message": {"content": '
            '[{"type": "thinking", "thinking": "..."}]}}',
            '{"type": "result", "subtype": "success", "result": "BODY only"}',
        ]
    )
    assert consolidation._extract_text_from_stream(stream) == "BODY only"


def test_extract_text_from_stream_empty_when_nothing_usable():
    assert consolidation._extract_text_from_stream("") == ""
    assert consolidation._extract_text_from_stream('{"type": "result"}') == ""
