"""Tests for ``agents.knowledge`` — CORAL's notes/skills ablation switch.

The load-bearing property is the *first* test: with ``knowledge=True`` the
generated CORAL.md must be byte-for-byte what upstream generated before the
flag existed. Otherwise the ablation's control condition is not a control.
"""

from __future__ import annotations

import subprocess

import pytest
import yaml

from coral.agent.heartbeat import HeartbeatAction, HeartbeatRunner
from coral.agent.manager import AgentManager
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
from coral.workspace.worktree import setup_shared_state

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


@pytest.mark.parametrize("knowledge", [True, False])
def test_worktree_does_not_advertise_ablated_dirs(tmp_path, knowledge):
    """Regression: the worktree symlinks leaked the knowledge channel.

    `setup_shared_state` linked every _SHARED_STATE_ITEMS entry unconditionally.
    With knowledge off the targets do not exist, so `.claude/notes` and
    `.claude/skills` became *dangling* symlinks — `ls .claude/` still showed the
    agent a notes and a skills directory the ablation had deleted. Caught in a
    live Condition A run, not by inspection.
    """
    coral_dir = tmp_path / ".coral"
    public = coral_dir / "public"
    public.mkdir(parents=True)
    _build_island_subtree(coral_dir, public, tmp_path, [], knowledge=knowledge)
    (coral_dir / "config_dir").write_text(str(tmp_path))

    wt = tmp_path / "wt"
    wt.mkdir()
    setup_shared_state(wt, coral_dir, ".claude", knowledge=knowledge)

    shared = wt / ".claude"
    for item in ("notes", "skills", "roles", "agents"):
        link = shared / item
        assert link.exists() is knowledge, f".claude/{item} presence should track knowledge"
        assert link.is_symlink() is knowledge, f".claude/{item} must not dangle"
    # Attempt plumbing is untouched by the ablation.
    for item in ("attempts", "logs", "heartbeat", "eval_logs"):
        assert (shared / item).exists(), f".claude/{item} must survive"


def test_restart_prompt_respects_knowledge_ablation():
    """The restart prompt is a second channel into the agent, injected on every
    respawn. It told Condition A agents to run `coral notes` and `coral skills`
    and to "consolidate scattered notes" — commands with nothing behind them.
    """
    build = AgentManager._build_score_prompt
    attempt = {"score": 0.7, "commit_hash": "abc123def456", "title": "t", "feedback": "f"}

    class _Fake:
        def __init__(self, knowledge):
            self.config = _config(knowledge=knowledge)

    on = build(_Fake(True), attempt, eval_count=3)
    off = build(_Fake(False), attempt, eval_count=3)

    for banned in ("coral notes", "coral skills", "scattered notes", "reusable skills"):
        assert banned in on, f"control restart prompt should mention {banned!r}"
        assert banned not in off, f"ablated restart prompt still mentions {banned!r}"
    for kept in ("coral log -n 10", "coral eval --tune", "Keep working"):
        assert kept in off, f"ablated restart prompt dropped {kept!r}"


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


def _from_yaml(tmp_path, agents: dict) -> CoralConfig:
    p = tmp_path / "task.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "task": {"name": "T", "description": "d"},
                "grader": {"entrypoint": "x:Y", "direction": "maximize"},
                "workspace": {"repo_path": "./seed"},
                "agents": agents,
            }
        )
    )
    return CoralConfig.from_yaml(p)


def test_yaml_empty_heartbeat_list_is_not_backfilled(tmp_path):
    """Regression: the *second* regrowth path, in `_preprocess`.

    `write_*_heartbeat`'s PROTECTED re-add is not the only way an empty
    heartbeat list came back to life. `_preprocess` back-fills every default
    the user did not name — and an empty list names nothing, so `heartbeat: []`
    in task.yaml regrew all four actions at their default intervals, i.e. was
    byte-identical to not setting it at all. A *partial* list must still be
    back-filled; only an explicitly empty one is taken at its word.
    """
    empty = _from_yaml(tmp_path, {"count": 2, "heartbeat": []})
    assert list(empty.agents.heartbeat) == []

    partial = _from_yaml(tmp_path, {"count": 2, "heartbeat": [{"name": "reflect", "every": 3}]})
    named = {a.name: a.every for a in partial.agents.heartbeat}
    assert named == {"reflect": 3, "consolidate": 10, "pivot": 5, "lint_wiki": 10}


def test_unreachable_every_disables_heartbeats_without_any_code_change(tmp_path):
    """Condition B is *also* reachable on pristine CORAL, with no source edit.

    Naming all four actions defeats `_preprocess` back-fill and the PROTECTED
    re-add (both key off absence), and an unreachable `every` means neither the
    interval check (`count % every == 0`) nor the plateau check
    (`streak >= every`) can ever fire. Recorded so the Task 3 write-up can state
    that the `protect` fix was a *defect fix*, not a prerequisite for the arm.
    """
    big = 1_000_000
    cfg = _from_yaml(
        tmp_path,
        {
            "count": 2,
            "heartbeat": [
                {"name": "reflect", "every": big},
                {"name": "consolidate", "every": big, "global": True},
                {"name": "pivot", "every": big, "trigger": "plateau"},
                {"name": "lint_wiki", "every": big, "global": True},
            ],
        },
    )
    actions = [
        HeartbeatAction(name=a["name"], every=a["every"], prompt="", trigger=a["trigger"])
        for a in default_local_actions(cfg) + default_global_actions(cfg)
    ]
    assert len(actions) == 4
    runner = HeartbeatRunner(actions)
    scores: list[float] = []
    for i in range(1, 13):
        scores.append(0.70)  # flat: maximises the plateau streak
        assert runner.check(local_eval_count=i, global_eval_count=2 * i, score_history=scores) == []


def test_condition_a_keeps_pivot_plateau_trigger():
    pivot = next(a for a in default_local_actions(_config(False)) if a["name"] == "pivot")
    assert pivot["trigger"] == "plateau"
    assert pivot["every"] == 5


def test_custom_prompt_survives_knowledge_off():
    cfg = _config(
        knowledge=False, heartbeat=[HeartbeatActionConfig(name="reflect", every=1, prompt="mine")]
    )
    assert default_local_actions(cfg)[0]["prompt"] == "mine"
