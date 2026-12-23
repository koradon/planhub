# CLI reference

## Status

active

## Overview

Command-line interface for Planhub (`planhub`), a Typer app installed as the
`planhub` console script.

## Entries

### `planhub init`

Create `.plan/issues` and `.plan/milestones`, and ensure the repo config file
(`.plan/config.yaml`) exists as a minimal stub (without overwriting). Then
interactively prompts for four sync defaults — `sync.github.default_assignees`,
`sync.github.default_labels`, `sync.closed_issues.policy`,
`sync.behavior.verbosity` — showing current values as defaults, and writes
only the answers that actually differ from what the file already has in
effect. Also offers to install/update the bundled `planhub-plan-artifacts`
Claude Code / Cursor / Codex / Antigravity skill.

| Option | Description |
| --- | --- |
| `--dry-run` | Preview paths and config questions; do not write or prompt |
| `--yes` / `-y` | Accept current config values without prompting (also accepts the skills prompt's default when `--skills`/`--no-skills` is omitted) |
| `--skills` / `--no-skills` | Install/update or skip the skill files; never prompts. Omitted: prompts on a TTY, skips otherwise |

Config prompts run only on a TTY when `--yes` was not passed; a non-interactive
shell (CI, redirected stdin) always skips them. A pre-existing
`.plan/config.yaml` that fails validation does not abort `init` — the prompt
step is skipped with a warning and the command still exits 0.

See [interactive config prompts](../specs/20260728-interactive-config-prompts.md)
for the full prompt/write contract, and
[plan artifact agent skills](../specs/20260727-plan-artifact-agent-skills.md)
for the install/update decision flow and skill content.

There is no `planhub setup` command and no global config file — see
[ADR-0007](../adr/0007-repository-only-configuration.md).

### `planhub pull`

Import GitHub Issues and Milestones into `.plan/`. Never writes to GitHub.

| Option | Description |
| --- | --- |
| `--dry-run` | Report what would be imported/overwritten without writing |
| `--force` | Overwrite an already-imported local issue file's title/body/labels/assignees/milestone/state from its current GitHub content, preserving local-only front matter keys (e.g. `id`). Without it, an already-imported issue's content is left untouched |
| `--verbose` | Accepted for symmetry with `sync`/`push`; no additional output today |
| `--compact` | Accepted for symmetry with `sync`/`push`; no additional output today |

Runs its local reconcile steps even without credentials (exit 0); import is
skipped when credentials are unavailable.

### `planhub push`

Create/update GitHub Issues and Milestones from `.plan/`, then archive closed
issues and milestones locally. Never imports from GitHub. Only items that differ
from GitHub are updated; the create/update counts are the writes GitHub accepted.

| Option | Description |
| --- | --- |
| `--dry-run` | Build/report the plan without applying create/update/archive writes |
| `--verbose` | Path-level planned changes (overrides config) |
| `--compact` | Concise summary output (overrides config) |

Requires credentials only when the plan has pending creates/updates; exits
non-zero in that case if credentials are missing. With nothing pending, push
still runs the local archive step and succeeds without credentials.

### `planhub sync`

Runs `planhub pull` then `planhub push`, printing both phases' summaries.
The Import line includes `pull`'s `overwrite N,` segment, which always reads
`overwrite 0,` here since `sync` never passes `--force`.

`--dry-run` performs the pull on a temporary copy of the planning documents, so
its create and update counts match those of the full sync.

| Option | Description |
| --- | --- |
| `--dry-run` | Build/report the plan without applying create/update/archive writes |
| `--verbose` | Path-level planned changes (overrides config) |
| `--compact` | Concise summary output (overrides config) |

Requires credentials for import/create/update. Missing credentials print a
warning; create/update that need the API then fail.

### `planhub issue <title>`

Create a GitHub issue immediately and write a root backlog file under
`.plan/issues/`.

Requires credentials and a GitHub `remote.origin.url`.

## Related

- Spec: [plan layout and init](../specs/20260719-plan-layout-and-init.md)
- Spec: [plan artifact agent skills](../specs/20260727-plan-artifact-agent-skills.md)
- Spec: [GitHub sync](../specs/20260719-github-sync.md)
- ADR: [0006 directional pull and push commands](../adr/0006-directional-pull-and-push-commands.md)
- Spec: [create issue command](../specs/20260719-create-issue-command.md)
- Spec: [interactive config prompts](../specs/20260728-interactive-config-prompts.md)
- ADR: [0007 repository-only configuration](../adr/0007-repository-only-configuration.md)
- User-facing overview: [README.md](../../README.md)
