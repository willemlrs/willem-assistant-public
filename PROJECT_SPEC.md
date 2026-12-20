# Project specification: willem-assistant

## 1. Purpose
`willem-assistant` is a personal assistant that runs locally on macOS.
It structures the day, filters mail, keeps a working memory, and runs daily routines without repeated manual work.

The assistant does not replace day-to-day conversations with Claude. It is a local executor that reads and writes a personal workspace (Notion, Gmail, Outlook, Google Calendar).

## 2. Data flow

1. **Claude (thinking interface)**
   - Decisions, tasks, and contacts that come out of a Claude conversation can be copied into Notion (`Calendrier` or `Inbox`).
2. **Notion (structured memory)**
   - Database `Calendrier`: Title, Date, Type (RDV, Rappel, Tâche, Email à envoyer), Status, Linked to, Notes.
   - Page `Inbox`: unsorted notes.
   - Page `Règles de l'assistant`: priorities, tone, and standing instructions.
3. **Mail and calendar**
   - Gmail and Outlook: read for triage, create drafts only. Nothing is sent.
   - Calendar: confirmed events for the coming days.
4. **Local Python engine**
   - Runs on macOS through `launchd`.
   - Morning briefing and evening triage.
   - Uses the Anthropic Messages API (`claude-haiku-5-5`) for classification and synthesis.

## 3. Safety rules

- **No automatic email sending.** The assistant may create drafts. It must never send mail.
- **Traceability.** Material actions are written to a journal or summarized for the user.
- **`--dry-run`.** Every routine can simulate external writes.

## 4. Routines

### Morning briefing
1. Read calendar events.
2. Read open Notion calendar tasks.
3. Read the Notion Inbox.
4. Ask Claude for a prioritized briefing.
5. Write the briefing locally and to Notion, then send a macOS notification.

### Evening triage
1. Scan mail received during the day on Gmail and Outlook.
2. Classify with Claude: reply, waiting, info, ignore.
3. Prepare reply drafts. Never send them.
4. Update the Notion calendar with new tasks or follow-ups.

## 5. Layout

```text
willem-assistant/
├── README.md
├── PROJECT_SPEC.md
├── .env.example
├── config/
│   ├── accounts.example.toml
│   └── profile.example.toml
├── core/
├── workflows/
├── scripts/
├── tests/
└── main.py
```
