# willem-assistant

A local personal assistant for macOS. It reads mail, calendar, and Notion, then writes a morning briefing and an evening triage. Claude is called through the Anthropic Messages API. Nothing is sent automatically.

I started it in June 2026 as a local tool to run my own day-to-day, before personal-agent products like Meta's Muse launched. I pushed it to GitHub in November 2026 when I shared it with my co-founders.

## What it does

- **Morning briefing.** Calendar, open Notion tasks, unread mail, weekly objectives, and recent activity, summarized by Claude.
- **Evening triage.** Gmail and Outlook messages from the day, classified as reply, waiting, info, or ignore. Reply drafts are created and never sent.
- **Calendar.** Confirmed events only. An unanswered invitation is not treated as a meeting.
- **Notion follow-up.** Rules, inbox, calendar entries, briefings, and failure alerts.
- **Memory.** Optional import of a Claude export, plus recent Claude Code sessions, kept as a working memory page.
- **Questions.** When something is unclear, the assistant writes a short question on a Notion page and applies the answer on the next run.
- **Follow-ups.** Evening triage can open a dated Notion task when a reply or a deadline is still open.

## Architecture

```text
core/         API clients, Claude engine, settings, budget, alerts
workflows/    morning briefing, evening triage, memory, questions, activity
scripts/      launchd plists and the installer
main.py       CLI
config/       account list and personal profile (examples only in git)
```

A scheduled run looks like this:

```text
launchd
  -> caffeinate + python main.py --morning|--evening --scheduled
    -> load .env, accounts, and config/profile.toml
    -> read Notion, mail, and calendar (each source can fail on its own)
    -> call Claude (Messages API)
    -> write the local report, then Notion unless --dry-run
    -> macOS notification, or a Notion alert if the routine fails
```

The morning job is scheduled at 06:00, with retries at 08:00, 10:00, and 12:00 if the day has not succeeded. The evening job is scheduled at 19:00, with retries at 21:00 and 23:00.

## How Claude is used

The engine lives in `core/ai_engine.py` and uses the official Anthropic Python SDK (`anthropic.Anthropic`, `messages.create`). The default model is `claude-haiku-5-5`.

Structured steps force a tool call:

1. `prendre_en_compte` — records facts and calendar updates from answers on the questions page.
2. `poser_questions` — records the next questions to ask.
3. `enregistrer_resumes` — records a summary of each Claude conversation used for memory.
4. `enregistrer_tri_emails` — records the triage decision, optional draft, and optional task for each email.
5. `enregistrer_tri_inbox` — records whether each inbox item becomes a calendar entry.
6. `cloturer_entrees` — records which open calendar entries are already done.

`AIEngine.structured()` sends `tool_choice={"type": "tool", "name": ...}`. If the model rejects a forced tool, the engine falls back to `tool_choice={"type": "auto"}` and asks for that tool only.

When the system prompt is at least 4,000 characters, it is sent with `cache_control={"type": "ephemeral"}`. If the API rejects the cache, the same call is retried without it.

On `claude-haiku-5*` models, the engine sets `thinking={"type": "adaptive"}` and `output_config={"effort": "medium"}`, and adds a 12,000-token headroom so the visible answer still fits in `max_tokens`.

`core/usage.py` estimates spend and stops further calls once the day reaches `DAILY_BUDGET_USD = 1.0`.

Personal briefing context is not hardcoded. Copy `config/profile.example.toml` to `config/profile.toml`.

## Reliability

Tests use in-memory fakes for Notion, Gmail, Outlook, and Claude. They do not call live APIs.

- `tests/test_resilience.py` checks the forced-tool fallback, the thinking headroom, and Notion retry rules.
- `tests/test_no_real_people.py` scans the repository against local names in `state/`. If those local files are absent, the test is skipped.
- Other tests cover scheduling windows, dry-run, draft creation, and the rule that no code path sends mail.

## Data and privacy

Everything runs on the local machine. Secrets stay in `.env`. Runtime data stays in `state/`, `logs/`, `briefings/`, and `credentials/`, all gitignored. This repository contains no real mailbox, calendar, or Notion data. Example files use placeholder names and `example.com` addresses.

## Install and configure

Requires macOS, Python 3.11 or later, and accounts for Anthropic, Notion, and the mail providers you use.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
cp config/accounts.example.toml config/accounts.toml
cp config/profile.example.toml config/profile.toml
```

Fill in `.env`, `config/accounts.toml`, and `config/profile.toml`. Put the Google OAuth desktop client file at `credentials/client_secret.json`, then connect each account:

```bash
.venv/bin/python main.py --auth all
.venv/bin/python main.py --check
.venv/bin/python main.py --morning --dry-run
.venv/bin/python main.py --evening --dry-run
```

Install the scheduled jobs:

```bash
scripts/install_launchd.sh
```

## Limits

This is a personal tool, not a product. It expects a Notion workspace with the pages named in `.env.example`, and it is written for one person's local machine.

The private version also automated LinkedIn reads. That part is excluded from this public version.

## License

MIT. See `LICENSE`.
