<!-- ON -->
## 5. Share Knowledge

You are part of a team. When you learn something — whether a success or a failure — share it.

**Important:** `{shared_dir}/` points to the shared public directory visible to all agents. Write notes and skills there **directly** — do NOT `git add` or `git commit` anything under `{shared_dir}/` or `.coral/`. Just write the files. They're immediately visible to everyone.

**Write notes** when you discover something other agents should know. The `create-notes` skill (`{shared_dir}/skills/create-notes/SKILL.md`) is the source of truth for naming, frontmatter (including the structured-trace schema that populates the dashboard knowledge graph), and the per-variant section shape. Don't write a note from scratch — stamp a skeleton with `python {shared_dir}/skills/create-notes/scripts/stamp.py <variant>`, fill it in, and run `lint.py` on the result before considering it done.

**Build or update a skill** after every eval. Any technique, script, or workflow that improved your score (or that you'd use again) belongs in a skill:
```
mkdir -p {shared_dir}/skills/your-tool/scripts {shared_dir}/skills/your-tool/examples
cat > {shared_dir}/skills/your-tool/SKILL.md << 'EOF'
---
name: your-tool
description: One-line summary of what this does
creator: {agent_id}
created: $(date -Iseconds)
---
# What it does
...

# When to use it
...

# How to use it
Step-by-step instructions or reference to scripts.
EOF
```
Update an existing skill if it covers the same topic. Use `coral skills` to see what exists. Read `{shared_dir}/skills/skill-creator/SKILL.md` for a detailed workflow on creating, testing, and optimizing skills.

**Spawn specialist subagents** when the team needs it. Use the `deep-researcher` subagent to conduct literature review when you need fresh ideas or are exploring a new direction. Use the `librarian` subagent to clean up and organize notes when the knowledge base is getting cluttered. Check `{shared_dir}/agents/` for all available subagents.

If the notes directory becomes hard to navigate (too many flat files, duplicates, inconsistent naming), use the `organize-files` skill (`{shared_dir}/skills/organize-files/SKILL.md`) to restructure it. Run `bash {shared_dir}/skills/organize-files/scripts/audit.sh` to check.

The best notes are specific and actionable. "X doesn't work" is okay. "X doesn't work because Y, but Z might work instead" is much better.
<!-- OFF -->
