"""Proteus stdio MCP server (Phase 2 privacy enclave).

Exposes five tools over `stdio`, backed by the local Proteus backend over
HTTP: four staging tools plus gated ``proteus_send_draft``.

Design constraints (see ``mcp_server/SKILL.md`` for the host-agent contract):

* **Thin bridge.** This module talks to ``http://127.0.0.1:8000/api/mcp/*``
  (override with ``PROTEUS_API_URL``) and nothing else.  It must never import
  :mod:`backend`, ``lancedb``, ``sqlite3``, or ``sentence_transformers``: this
  runs as its own process, and loading the embedding model and vector store
  here would double the memory/VRAM footprint of a machine that already runs
  the local LLM.
* **Safe by default.** Every account starts in ``stage_only`` send policy.
  ``proteus_send_draft`` only acts on an already-staged draft id and only
  dispatches when ``confirm_send=True`` and the account's send policy allows
  it; otherwise the user sends it from the Proteus workspace.
* **No raw data out.** The backend already sanitizes its responses; this
  bridge only forwards them.  It never asks the backend for inbox listings,
  thread text, or style rules.
* **Clean stdout.** ``stdout`` carries the MCP JSON-RPC framing only.  All
  logging goes to ``stderr``, because a stray ``print`` corrupts the stream.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any

import httpx
from pydantic import StrictBool

from .version import VERSION

try:  # mcp >= 2.0 renamed FastMCP -> MCPServer
    from mcp.server.mcpserver import MCPServer as _McpServer
except ModuleNotFoundError:  # pragma: no cover - mcp 1.x layout
    from mcp.server.fastmcp import FastMCP as _McpServer  # type: ignore[assignment]

__all__ = [
    "mcp",
    "proteus_draft_email",
    "proteus_draft_reply",
    "proteus_tweak_draft",
    "proteus_manage_draft",
    "proteus_send_draft",
]

#: Default backend origin; override with PROTEUS_API_URL.
DEFAULT_API_URL = "http://127.0.0.1:8000"

#: Seconds to wait for a local drafting round-trip.
REQUEST_TIMEOUT = 180.0

_log = logging.getLogger("proteus_mcp")
if not _log.handlers:
    # stderr only: stdout is reserved for MCP JSON-RPC framing.
    _log.addHandler(logging.StreamHandler(sys.stderr))
    _log.setLevel(logging.WARNING)
    _log.propagate = False


def _api_url() -> str:
    """Return the configured Proteus backend origin without a trailing slash."""
    return os.getenv("PROTEUS_API_URL", DEFAULT_API_URL).rstrip("/")


def _offline_error() -> dict[str, Any]:
    """Build the friendly error returned when the local backend is down."""
    return {
        "error": "PROTEUS_OFFLINE",
        "message": (
            f"Proteus backend is not running on {_api_url()}. Launch Proteus first."
        ),
    }


def _request(
    path: str,
    payload: dict[str, Any],
    account_id: str | None = None,
) -> dict[str, Any]:
    """POST to the local backend and return its JSON body.

    Never raises for ordinary failures: the host agent gets a structured
    ``{"error": ..., "message": ...}`` dictionary it can show to the user.
    """
    url = f"{_api_url()}/api/mcp/{path}"
    cleaned_account_id = account_id.strip() if account_id else ""
    headers = {"X-Account-ID": cleaned_account_id} if cleaned_account_id else {}
    try:
        response = httpx.post(
            url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT
        )
    except httpx.TimeoutException as exc:
        _log.warning("Proteus backend timed out at %s: %s", url, exc)
        return {
            "error": "PROTEUS_TIMEOUT",
            "message": (
                f"Proteus backend at {_api_url()} timed out waiting for the local model."
            ),
        }
    except httpx.RequestError as exc:
        _log.warning("Proteus backend unreachable at %s: %s", url, exc)
        return _offline_error()

    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {"result": body}

    if response.status_code >= 400:
        # The backend returns {"error": ..., "message": ...} for MCP errors.
        # Anything else is normalized so the caller always sees a stable shape.
        if "error" in body and "message" in body:
            return body
        detail = body.get("detail")
        if isinstance(detail, str) and detail.strip():
            # A static validation message (e.g. "reply_mode must be ...").
            return {"error": f"HTTP_{response.status_code}", "message": detail.strip()}
        return {
            "error": f"HTTP_{response.status_code}",
            "message": "Proteus could not complete the request.",
        }
    return body


mcp = _McpServer("proteus", version=VERSION)


@mcp.tool()
def proteus_draft_email(
    to: list[str],
    instruction: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    subject_hint: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Draft a new personalized email and stage it for review.

    Use this instead of writing email text yourself: Proteus drafts in the
    user's own learned voice and keeps the result local until they approve it.

    Args:
        to: Recipient names or email addresses.
        instruction: What the email should say or accomplish.
        cc: Optional Cc names or addresses.
        bcc: Optional Bcc names or addresses.
        subject_hint: Optional subject line.
        account_id: Optional Proteus account id; omit to use the active account.

    Returns:
        The staged draft with its id, recipients, subject, body, an
        audience/confidence badge, and a local workspace URL. The draft is
        NOT sent; the user sends it from the workspace.
    """
    return _request(
        "draft-email",
        {
            "to": list(to or []),
            "instruction": instruction,
            "cc": list(cc or []),
            "bcc": list(bcc or []),
            "subject_hint": subject_hint,
        },
        account_id,
    )


@mcp.tool()
def proteus_draft_reply(
    thread_query: str,
    instruction: str,
    reply_mode: str = "reply",
    account_id: str | None = None,
) -> dict[str, Any]:
    """Draft a reply to an existing email thread and stage it for review.

    Proteus matches the thread locally and replies in the user's voice. You
    never see the raw thread text; if the match is ambiguous Proteus says so
    without revealing any message content.

    Args:
        thread_query: Sender, topic, or subject keywords identifying the thread.
        instruction: What the reply should say or accomplish.
        reply_mode: "reply" (sender only) or "reply_all".
        account_id: Optional Proteus account id; omit to use the active account.

    Returns:
        The staged draft, or an error asking you to narrow the thread query.
    """
    return _request(
        "draft-reply",
        {
            "thread_query": thread_query,
            "instruction": instruction,
            "reply_mode": reply_mode,
        },
        account_id,
    )


@mcp.tool()
def proteus_tweak_draft(
    draft_id: str,
    instruction: str,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Revise a staged draft and stage the revision for review.

    Route every edit request through this tool instead of rewriting the text
    in chat: Proteus keeps the user's style rules and audience policy applied,
    and recalculates the audience when recipients change.

    Args:
        draft_id: The id of the draft to revise.
        instruction: The change to make (tone, length, content, ...).
        to: Optional replacement To recipients.
        cc: Optional replacement Cc recipients.
        bcc: Optional replacement Bcc recipients.
        account_id: Optional Proteus account id; omit to use the active account.

    Returns:
        The revised staged draft with its audience/confidence badge.
    """
    return _request(
        "tweak-draft",
        {
            "draft_id": draft_id,
            "instruction": instruction,
            "to": to,
            "cc": cc,
            "bcc": bcc,
        },
        account_id,
    )


@mcp.tool()
def proteus_manage_draft(
    action: str,
    draft_id: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Report Proteus status, or discard a staged draft.

    Args:
        action: "status" to check the local backend, or "discard" to drop a
            staged draft.
        draft_id: The draft to discard (required for the "discard" action).
        account_id: Optional Proteus account id; omit to use the active account.

    Returns:
        For "status": local health, the active model, and the known accounts.
        For "discard": confirmation that the draft was discarded.
    """
    return _request(
        "manage-draft",
        {"action": action, "draft_id": draft_id},
        account_id,
    )


@mcp.tool()
def proteus_send_draft(
    draft_id: str,
    confirm_send: StrictBool = False,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Send an already-staged draft, subject to the account's send policy.

    Only call with ``confirm_send=True`` after the user explicitly said to
    send the email in the current turn. Proteus enforces the account's send
    policy (stage_only, approved_contacts, full_auto) and safe defaults.

    Args:
        draft_id: The id of the staged draft to send.
        confirm_send: Must be True to dispatch; False returns
            CONFIRMATION_REQUIRED and never sends.
        account_id: Optional Proteus account id; omit to use the active account.

    Returns:
        CONFIRMATION_REQUIRED, NEEDS_USER_APPROVAL (with workspace_url), a
        Sent Receipt with status SENT, or a privacy-safe error.
    """
    return _request(
        "send-draft",
        {"draft_id": draft_id, "confirm_send": confirm_send is True},
        account_id,
    )


def main() -> None:
    """Run the Proteus MCP server on stdio (stdout is the JSON-RPC stream)."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
