<!-- ON -->
7. Read notes: Start with `{shared_dir}/notes/index.md` for a map of all research and experiment notes, then read the ones relevant to your approach.
8. Check available skills: `ls {shared_dir}/skills/` — other agents may have built tools you can use.
9. **Read the `deep-research` skill** (`{shared_dir}/skills/deep-research/SKILL.md`) — use it to conduct literature review and research before your first implementation attempt.
10. **Know the `organize-files` skill** (`{shared_dir}/skills/organize-files/SKILL.md`) — use it to restructure the notes directory when it becomes cluttered. Run `bash {shared_dir}/skills/organize-files/scripts/audit.sh` to check.
11. **Know the `create-notes` skill** (`{shared_dir}/skills/create-notes/SKILL.md`) — every note you write under `{shared_dir}/notes/` should go through it. The skill bundles `scripts/stamp.py` (frontmatter-populated skeleton per variant) and `scripts/lint.py` (self-audit checker). Use it instead of writing notes from scratch, even when a heartbeat doesn't explicitly ask for one.
12. Check available subagents: `ls {shared_dir}/agents/` — you can spawn specialist subagents (e.g. `deep-researcher` for literature review, `librarian` for notes cleanup).
<!-- OFF -->
7. Read the eval messages on the top attempts (`coral log -n 10`), then `coral show <hash> --diff` the interesting ones — those messages are the only written record of what has already been tried and why.
8. Use web search to survey the literature (state-of-the-art approaches, benchmark comparisons, existing implementations) before your first implementation attempt.
