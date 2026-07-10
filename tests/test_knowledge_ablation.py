"""Tests for ``agents.knowledge`` — CORAL's notes/skills ablation switch.

The load-bearing property is the *first* test: with ``knowledge=True`` the
generated CORAL.md must be byte-for-byte what upstream generated before the
flag existed. Otherwise the ablation's control condition is not a control.
"""

from __future__ import annotations

import subprocess

import pytest

from coral.config import AgentConfig, CoralConfig, GraderConfig, HeartbeatActionConfig, TaskConfig
from coral.hub.heartbeat import (
    default_global_actions,
    default_local_actions,
    read_agent_heartbeat,
    read_global_heartbeat,
    write_agent_heartbeat,
    write_global_heartbeat,
)
from coral.template.coral_md import generate_coral_md
from coral.workspace.project import _build_island_subtree

UPSTREAM_REF = "upstream-base"


def _config(knowledge: bool = True, heartbeat: list | None = None) -> CoralConfig:
    return CoralConfig(
        task=TaskConfig(name="JSSP", description="minimise makespan", tips="be fast"),
        grader=GraderConfig(entrypoint="x:Y", direction="maximize"),
        agents=AgentConfig(
            count=2,
            knowledge=knowledge,
            heartbeat=AgentConfig().heartbeat if heartbeat is None else heartbeat,
        ),
    )


def _upstream_template() -> str:
    """The pre-flag template, read straight out of git."""
    return subprocess.run(
        ["git", "show", f"{UPSTREAM_REF}:coral/template/coral.md.template"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_knowledge_on_renders_byte_identical_to_upstream():
    """knowledge=True must reproduce upstream CORAL.md exactly.

    Renders the *upstream* template with the same substitutions generate_coral_md
    makes, and compares against our spliced render. Any drift in a knowledge
    block silently changes the control condition of the Task 3 ablation, so this
    is asserted on bytes, not on structure.
    """
    cfg = _config(knowledge=True)
    ours = generate_coral_md(cfg, agent_id="captain-nemo", shared_dir=".claude")

    theirs = _upstream_template().format(
        task_name=cfg.task.name,
        task_description=cfg.task.description,
        tips_section=f"\n## Tips\n{cfg.task.tips}\n",
        score_direction="higher is better",
        agent_id="captain-nemo",
        shared_dir=".claude",
    )
    assert ours == theirs


def test_knowledge_off_strips_every_knowledge_reference():
    md = generate_coral_md(_config(knowledge=False), agent_id="captain-nemo", shared_dir=".claude")
    for banned in (
        ".claude/notes",
        ".claude/skills",
        ".claude/roles",
        ".claude/agents",
        "coral notes",
        "coral skills",
        "create-notes",
        "deep-research",
        "organize-files",
        "skill-creator",
        "librarian",
        "deep-researcher",
        "focus note",
        "role file",
        "role description",
        "consolidate",
    ):
        assert banned not in md, f"knowledge=False CORAL.md still mentions {banned!r}"

    # The non-knowledge machinery must survive the ablation.
    for kept in ("coral eval", "coral log", "coral show", "--tune", "Lane", "Posture", "Reviewer"):
        assert kept in md, f"knowledge=False CORAL.md dropped {kept!r}"


def test_knowledge_off_still_renders_placeholders():
    md = generate_coral_md(_config(knowledge=False), agent_id="ahab", shared_dir=".codex")
    assert "{" not in md.replace("{shared_dir}", "") or "{agent_id}" not in md
    assert "ahab" in md and ".codex" in md


@pytest.mark.parametrize("knowledge", [True, False])
def test_island_subtree_seeding_matches_knowledge_flag(tmp_path, knowledge):
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    public.mkdir(parents=True)
    _build_island_subtree(coral_dir, public, tmp_path, [], knowledge=knowledge)

    for sub in ("notes", "skills", "agents", "roles"):
        assert (public / sub).is_dir() is knowledge, f"{sub} presence should track knowledge"
    # Attempt/eval plumbing is untouched by the ablation.
    for sub in ("attempts", "logs", "heartbeat", "eval_logs"):
        assert (public / sub).is_dir()
    if knowledge:
        assert (public / "skills" / "deep-research").is_dir()
        assert (public / "agents" / "librarian.md").is_file()


def test_knowledge_off_drops_note_writing_heartbeats():
    on, off = _config(True), _config(False)
    assert {a["name"] for a in default_local_actions(on)} == {"reflect", "pivot"}
    assert {a["name"] for a in default_global_actions(on)} == {"consolidate", "lint_wiki"}

    assert {a["name"] for a in default_local_actions(off)} == {"reflect", "pivot"}
    assert default_global_actions(off) == []

    reflect_off = next(a for a in default_local_actions(off) if a["name"] == "reflect")
    assert "notes/experiments" not in reflect_off["prompt"]
    assert "create-notes" not in reflect_off["prompt"]
    reflect_on = next(a for a in default_local_actions(on) if a["name"] == "reflect")
    assert "create-notes" in reflect_on["prompt"]


def test_empty_heartbeat_list_is_honoured_only_without_protect(tmp_path):
    """Regression: `agents.heartbeat: []` silently regrew reflect + consolidate.

    ``write_*_heartbeat`` re-adds the protected actions when they are absent.
    That turned Condition B ("disable all heartbeats") into a no-op. ``protect``
    is the opt-out; without it CORAL still injects reflect/consolidate.
    """
    coral_dir = tmp_path
    (coral_dir / "public").mkdir(parents=True)

    write_agent_heartbeat(coral_dir, "a1", [])
    write_global_heartbeat(coral_dir, [])
    assert [a["name"] for a in read_agent_heartbeat(coral_dir, "a1")] == ["reflect"]
    assert [a["name"] for a in read_global_heartbeat(coral_dir)] == ["consolidate"]

    write_agent_heartbeat(coral_dir, "a1", [], protect=False)
    write_global_heartbeat(coral_dir, [], protect=False)
    assert read_agent_heartbeat(coral_dir, "a1") == []
    assert read_global_heartbeat(coral_dir) == []


def test_condition_b_config_yields_no_actions():
    cfg = _config(knowledge=True, heartbeat=[])
    assert default_local_actions(cfg) == []
    assert default_global_actions(cfg) == []


def test_condition_a_keeps_pivot_plateau_trigger():
    pivot = next(a for a in default_local_actions(_config(False)) if a["name"] == "pivot")
    assert pivot["trigger"] == "plateau"
    assert pivot["every"] == 5


def test_custom_prompt_survives_knowledge_off():
    cfg = _config(
        knowledge=False, heartbeat=[HeartbeatActionConfig(name="reflect", every=1, prompt="mine")]
    )
    assert default_local_actions(cfg)[0]["prompt"] == "mine"
