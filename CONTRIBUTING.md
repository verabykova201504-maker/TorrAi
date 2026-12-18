# Contributing to TorrAi

Спасибо за интерес к проекту! / Thanks for your interest in TorrAi!

Проект ведётся на двух языках: русская и английская документация должны оставаться
синхронными. Код, имена и сообщения коммитов — на английском.

## Setup

```powershell
python -m pip install -r requirements.txt
python run.py
```

Python 3.10+ is required. The app creates `~/.torrai` on first launch. No synthetic demo release
is added: import a real model by URL, file, `.torrent` or magnet to use the UI and chat. Without
a real GGUF the chat reports an explicit error instead of imitating an answer.

## Checks

```powershell
python tools/check_docs.py
python -m unittest discover -s tests -v
python tests/smoke_ui.py
$env:PYTHONPATH='.'; python tests/simulate_process.py
```

Run at least the docs check and the relevant tests before opening a pull request.

## Commit convention

Use [Conventional Commits](https://www.conventionalcommits.org/) in English:

```text
feat: add per-release upload quota
fix: keep chat input disabled until the model is ready
docs: sync RU/EN architecture diagrams
test: cover R33 receipt conflict
chore: update topics and Pages metadata
```

Keep commits atomic: one logical change per commit.

## GitHub workflow (W1–W7)

These rules are mandatory and mirrored in [AGENTS.md](AGENTS.md) and
[docs/RULES.md](docs/RULES.md):

1. **W1** — update both Russian and English docs when behavior or features change.
2. **W2** — use atomic Conventional Commits.
3. **W3** — push completed work to `origin/main`; do not leave uncommitted changes.
4. **W4** — keep the repository description, topics, homepage and README keywords current.
5. **W5** — never commit secrets, `~/.torrai`, `mesh_secret`, keys, model weights or torrents.
6. **W6** — run `python tools/check_docs.py` and relevant tests before pushing.
7. **W7** — follow the [development plan](docs/PLAN.en.md): pick a task by priority, add new
   scope to the plan with an ID and acceptance criteria first, and update its status in the
   same commit.

Before starting work, read [docs/PLAN.en.md](docs/PLAN.en.md) (or
[docs/PLAN.md](docs/PLAN.md)). P0 must be finished before P1, and P1 before P2 unless the
user explicitly decides otherwise.

One-command sync (docs check, tests, commit, push):

```powershell
powershell -File tools/sync_github.ps1 -Message "feat: add per-release upload quota"
```

## Pull request checklist

- [ ] The change is focused and does not include unrelated files.
- [ ] The task exists in the [development plan](docs/PLAN.en.md) and its status is updated (W7).
- [ ] Acceptance criteria from the plan are met.
- [ ] RU and EN documentation are updated (W1).
- [ ] `python tools/check_docs.py` passes (W6).
- [ ] Relevant unit/UI/simulation tests pass (W6).
- [ ] No secrets, keys, model weights or torrents are added (W5).
- [ ] GitHub metadata is updated if the project scope changed (W4).

## Code style

- Follow the structure, naming and patterns of the surrounding code.
- Prefer the standard library; add dependencies only when they are clearly justified.
- Keep the UI thread free of blocking I/O.
- Do not weaken verification rules R1–R33; changes to trust logic need tests and documentation.

## Documentation map

| File | Purpose |
|---|---|
| `README.md` | short bilingual landing page |
| `docs/README.ru.md`, `docs/README.en.md` | detailed guides |
| `docs/ARCHITECTURE.ru.md`, `docs/ARCHITECTURE.en.md` | Mermaid architecture diagrams |
| `docs/RULES.md`, `docs/RULES.en.md` | rules R1–R33 and workflow rules W1–W7 |
| `docs/PLAN.md`, `docs/PLAN.en.md` | development plan: priorities, task IDs, acceptance criteria and UI specification |
| `docs/index.md` | GitHub Pages landing page |

## Security

Do not open a public issue containing tokens, private keys, `mesh_secret`, personal paths or
model weights. See [SECURITY.md](SECURITY.md).
