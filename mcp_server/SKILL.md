---
name: proteus-mcp
description: "Draft email through Proteus's local privacy enclave."
version: 1.0.0
author: Chirag Prasad (ChiragPrasad2006), Hermes Agent
license: MIT
platforms: [windows, linux, macos]
metadata:
  hermes:
    tags: [mcp, email, privacy, proteus, drafting]
    related_skills: [proteus-backend-api]
---

# Proteus MCP (Phase 1 privacy enclave)

Proteus exposes four MCP tools that draft email **inside the user's own
machine**. The user's mailbox, learned style, and contacts never leave it;
the agent receives only a finished draft, an audience/confidence badge, and a
local workspace link.

This is a **stage-only** phase. There is no send tool and no automatic
dispatch. Every draft comes back as `PENDING_REVIEW`.

## When to Use

Use these tools whenever a request involves writing, replying to, or editing
an email on the user's behalf.

**Do not use for:** sending (not possible in Phase 1), reading the inbox, or
answering questions about the user's mail history.

## The four tools

| Tool | Use it for |
|---|---|
| `proteus_draft_email(to, instruction, cc, bcc, subject_hint, account_id)` | A new email |
| `proteus_draft_reply(thread_query, instruction, reply_mode, account_id)` | A reply to an existing thread |
| `proteus_tweak_draft(draft_id, instruction, to, cc, bcc, account_id)` | Any revision of a staged draft |
| `proteus_manage_draft(action, draft_id, account_id)` | `status` (health/accounts) or `discard` |

Pass `account_id` when the user has more than one Proteus account; omit it to
use the active account.

## Contract

**1. Always delegate drafting to Proteus.**
Never compose email text yourself — not in your reply, not in a scratch buffer.
Your own prose would carry the wrong voice and would have no access to the
user's learned style. Call the tool, then render what it returns.

**2. Never ask for raw mailbox data.**
Do not request, accept, or display inbox listings, thread text, contact lists,
or personal style rules. Proteus enforces this at the API boundary; asking for
it will not work, and it is a privacy violation to try. If a tool returns
`NO_MATCHING_THREAD` or `AMBIGUOUS_THREAD`, ask the user to be **more specific
about the sender or topic** — never ask them to paste the thread.

**3. Render the draft exactly as returned.**
Show the user a preview block with:

- **To** (and Cc/Bcc when present)
- **Subject**
- **Body** — verbatim, unmodified, including line breaks
- **Audience badge** — `explainability.audience_type`
  (`1on1_private` / `group_cc` / `broadcast_bcc`)
- **Confidence badge** — `explainability.confidence_level`
  (`high` / `medium` / `low`)
- **Workspace link** — `workspace_url`

Do not summarize, paraphrase, "clean up", or reflow the body. The user is
approving exact text.

**4. Route every edit through `proteus_tweak_draft`.**
When the user says "make it shorter" / "more casual" / "add X", call
`proteus_tweak_draft(draft_id=..., instruction=...)` and render the returned
draft. Do not rewrite the body in chat and do not reuse the old draft id.
Changing recipients is also a tweak — pass the new `to`/`cc`/`bcc` so the
audience is recalculated.

**5. The user sends it.**
Phase 1 has no send path. After showing the draft, tell the user to open the
`workspace_url` and click Send there. Never imply an email was sent.

## Error handling

| Error | What to do |
|---|---|
| `PROTEUS_OFFLINE` | Tell the user to launch Proteus, then retry. |
| `PROTEUS_TIMEOUT` | Local drafting took too long; retry once or check Ollama status. |
| `NO_MATCHING_THREAD` | Ask for a more specific sender or topic. |
| `AMBIGUOUS_THREAD` | Ask which sender or topic they meant. Do not guess. |
| `AMBIGUOUS_RECIPIENT` | Ask for the recipient's email address. |
| `UNKNOWN_RECIPIENT` | Ask for the recipient's email address. |
| `INBOX_UNAVAILABLE` | The local mailbox could not be read. Wait and retry once; do not re-query with different topics. |
| `DRAFT_NOT_FOUND` | The draft was discarded or belongs to another account; start over. |

## Pitfalls

| Pitfall | Fix |
|---|---|
| Writing the email yourself because the tool errored | Retry or report the error; never substitute your own prose. |
| Pasting the body into a chat message as a summary | Render it verbatim in the preview block. |
| Sending mail "for convenience" | Impossible in Phase 1 — the user clicks Send in the workspace. |
| Asking the user to paste the thread when matching fails | Ask only for sender/topic keywords. |
| Reusing a stale `draft_id` after an edit | Use the `draft_id` from the most recent tool result. |
| Leaking the body into a cloud transcript | Keep the draft inside the preview block the tool result provides. |

## Verification

A draft is ready to show the user when the tool result contains `draft_id`,
`status == "PENDING_REVIEW"`, a `body`, an `explainability` badge, and a
`workspace_url`. Anything else is an error to be reported, not a draft.
