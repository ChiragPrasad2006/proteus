---
name: proteus-mcp
description: "Draft and (when allowed) send email through Proteus's local privacy enclave."
version: 2.0.0
author: Chirag Prasad (ChiragPrasad2006), Hermes Agent
license: MIT
platforms: [windows, linux, macos]
metadata:
  hermes:
    tags: [mcp, email, privacy, proteus, drafting, sending]
    related_skills: [proteus-backend-api]
---

# Proteus MCP (Phase 2 privacy enclave)

Proteus exposes five MCP tools that draft email **inside the user's own
machine**. The user's mailbox, learned style, and contacts never leave it;
the agent receives only a finished draft, an audience/confidence badge, a
local workspace link, and — when a send is explicitly authorized — a receipt.

Drafts are staged as `PENDING_REVIEW`. Sending is gated by the account's
send policy and requires `confirm_send=True`.

## When to Use

Use these tools whenever a request involves writing, replying to, editing, or
sending an email on the user's behalf.

**Do not use for:** reading the inbox or answering questions about the user's
mail history.

## The five tools

| Tool | Use it for |
|---|---|
| `proteus_draft_email(to, instruction, cc, bcc, subject_hint, account_id)` | A new email |
| `proteus_draft_reply(thread_query, instruction, reply_mode, account_id)` | A reply to an existing thread |
| `proteus_tweak_draft(draft_id, instruction, to, cc, bcc, account_id)` | Any revision of a staged draft |
| `proteus_manage_draft(action, draft_id, account_id)` | `status` (health/accounts) or `discard` |
| `proteus_send_draft(draft_id, confirm_send, account_id)` | Send an already-staged draft under the account's send policy |

Pass `account_id` when the user has more than one Proteus account; omit it to
use the active account.

## Send policies

Each account stores one send policy (default `stage_only`, set by the user in
the workspace Style Profile → MCP Agent Controls):

| Policy | Behaviour |
|---|---|
| `stage_only` | Default. `proteus_send_draft` never sends. It returns `NEEDS_USER_APPROVAL` with a `workspace_url`; the user reviews and sends in the workspace. |
| `approved_contacts` | Sends only when every To/Cc/Bcc recipient already has a sent-mail profile in this account. Any new/unknown recipient returns `NEEDS_USER_APPROVAL` with a `workspace_url` (Proteus never reveals which contact is unknown). |
| `full_auto` | Sends any staged draft once `confirm_send=True` is passed. |

`proteus_send_draft` never accepts raw subject, body, or recipient text. It only
acts on a `draft_id` already staged for that account.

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

**5. Never send without an explicit instruction.**
NEVER call `proteus_send_draft(confirm_send=True)` without an explicit
"send it" (or equivalent) from the user in the **current turn**. Staging or
tweaking a draft is not permission to send. If the user has not explicitly
confirmed in this turn, pass `confirm_send=False` or stop at the staged draft.

**6. Show the Sent Receipt after a send.**
On `status == "SENT"`, immediately display the verbatim **Sent Receipt** to the
user:

- **To**, **Cc**, **Bcc** (as returned in `receipt`)
- **Subject** — `receipt.subject`
- **Body** — `receipt.body`, verbatim
- **Sent At** — `sent_at`

**7. Respect Black Box mode and approval gates.**
When `redacted == True` (**Black Box** mode), the response intentionally omits
subject and body (`subject: null`, `body: null`, `receipt.subject: null`,
`receipt.body: null`). When `status == "NEEDS_USER_APPROVAL"` (or
`CONFIRMATION_REQUIRED`), the draft is locked inside Proteus's local enclave.
In both cases, tell the user the draft is locked inside Proteus's local
enclave and display the clickable `workspace_url` so they can review and send
it there. Never claim an email was sent unless `status == "SENT"`.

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
| `SEND_FAILED` | The local mail connector could not send. Show `workspace_url` and let the user retry there. |

## Pitfalls

| Pitfall | Fix |
|---|---|
| Writing the email yourself because the tool errored | Retry or report the error; never substitute your own prose. |
| Pasting the body into a chat message as a summary | Render it verbatim in the preview block. |
| Calling `proteus_send_draft(confirm_send=True)` without an explicit "send it" in the current turn | Ask for explicit confirmation first; never infer consent. |
| Re-sending with raw subject/body overrides | Impossible — `proteus_send_draft` only accepts `draft_id` and `confirm_send`. |
| Claiming success on `NEEDS_USER_APPROVAL` or `CONFIRMATION_REQUIRED` | Say it is locked inside the local enclave and show `workspace_url`. |
| Asking the user to paste the thread when matching fails | Ask only for sender/topic keywords. |
| Reusing a stale `draft_id` after an edit | Use the `draft_id` from the most recent tool result. |
| Leaking the body into a cloud transcript on Black Box accounts | Black Box responses omit subject/body; do not ask the user to paste them. |

## Verification

A draft is ready to show the user when the tool result contains `draft_id`,
`status == "PENDING_REVIEW"`, an `explainability` badge, and a `workspace_url`
(plus `body` unless `redacted == True`). A send is confirmed only when the
result contains `status == "SENT"`, `sent_at`, and a `receipt`.
