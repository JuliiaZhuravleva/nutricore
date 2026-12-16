# CLAUDE.md — Nutricore

Telegram bot for tracking food and body metrics: FastAPI + python-telegram-bot, OpenAI for
food reading, PostgreSQL, Redis + Celery. Layout, patterns, tutorials and troubleshooting:
[docs/ai-assistant-guide.md](docs/ai-assistant-guide.md). Docs index: [docs/README.md](docs/README.md).

## Verify

- **Tests:** `./scripts/test.sh` (full, ~6 min), `./scripts/test.sh tests/test_x.py -k name -x`.
  Never `poetry run pytest` or a bare `python -m pytest`: they pick the wrong venv (see the
  script's header).
- **Postgres:** the default gate is SQLite and hides Postgres-only failures; run the
  `TWO_PEOPLE_DB_URL` cases against a real Postgres before handing off DB work.
- **Format only the files you touched:** `black <files>`, `isort --profile black <files>`.
  The repo is not uniformly black-clean; never reformat `app/` or `tests/` wholesale.
- **Screens:** a new or changed bot screen is walked in the sim (`scripts/sim.sh`) and
  looked at before release.

## Layers

`app/api/v1` (routes) → `app/services` (logic, bot screens) → `app/crud` (DB access, no
logic) → `app/models` (SQLAlchemy 2.0, `select()` style) / `app/schemas` (Pydantic v2).
Bot handlers: `app/services/telegram.py`. Celery tasks: `celery_app/tasks/`, listed in
`celery_app.py` `include=[...]`, scheduled ones in `beat_schedule`.

- A model change ships with an Alembic migration (`alembic revision --autogenerate`, then
  read it); keep a single linear head.
- Tests patch `SessionLocal` on the module that uses it; SQLite drops tzinfo on read-back.
- A test with a fixed date freezes the module's `datetime`, or it breaks on the wall clock.

## Bot text

- **Never a wall of text**, text fallbacks included: a bold title, one short line of what it
  is, then short lines or `• ` points; secondary detail in `<blockquote expandable>`.
  `tests/test_no_wall_of_text.py` checks long screens; add a new long screen to its list.
- **Gender-neutral strings** («✅ Готово», never «Сделала»): the repo is public and the bot
  is for anyone.
- A line waiting on the model says «читаю…» until the answer replaces it.
- A result holding an undo gets «✅ ОК» first; the tap takes the buttons away (`close_row.py`).
- A big user-visible release adds one item to `app/services/bot_news.py`.

## Public repo

The repo is public. No secrets (`.env` is gitignored; see `.env.example`), and no owner's
personal data in code, tests or commit messages: real meals, voice notes, prod numbers.
Invent test data.

## Release

Built here, shipped by `openclaw-setup` on the Mac mini — [docs/RELEASE.md](docs/RELEASE.md).
Release work goes out as a pushed **feature branch**, released with `nutricore-release
<branch>`; never merge it to `main` by hand. Flag any new *required* env var in the release
note: it is the one manual step on the server side. Work already on `main` deploys with
`claw-deploy release nutricore`.

## Product

Stage status: [docs/stages/README.md](docs/stages/README.md) (canonical), mirrored in
`ROADMAP.md`. Tie-breaker for product choices: [docs/product-philosophy.md](docs/product-philosophy.md).
