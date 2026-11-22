# Project Instructions for AI Agents

This file provides instructions and context for AI coding agents working on this project.

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:1105d646 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/core-concepts/sync-concepts.md for details and anti-patterns.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.
<!-- END BEADS INTEGRATION -->


## Build & Test

uv lives at `~/.local/bin/uv` (Python 3.12 is pinned in `.python-version`).

```bash
uv sync                      # install deps (+ --extra logos to regenerate logo PNGs)
uv run pytest -q             # full test suite (no network)
uv run ruff format . && uv run ruff check .
uv run pyright               # type check (dev dep; needs libatomic for its bundled node)
uv run python -m vezina      # run the bot (needs DISCORD_TOKEN, see README)
```

## Architecture Overview

discord.py bot, one guild. `bot.py` opens shared services (`bot.db` SQLite via
`db.py` + `migrations/*.sql`, `bot.nhl` NHL API client) and auto-loads every
module in `vezina/cogs/`. Decision logic lives in pure packages (`layout`,
`games`, `moderation`, `feeds`, `onboarding`, `roles`, `teammods`); cogs are the
thin Discord layer. Channel/category names come only from `names.py`.

## Conventions & Patterns

- Pure logic + unit tests first; cogs stay thin and are tested with fakes/AsyncMock.
- Never hard-delete text channels: use `services.archive.archive_channel`.
- Cogs contribute `/setup` work via a class attribute `setup_steps = ((order, fn),)`;
  never use import-time registries (load_extension re-executes cog modules).
- Persistent buttons use `DynamicItem`/`View(timeout=None)` registered in `cog_load`.
- Schema changes: add a new numbered migration; never edit an applied one.
