"""Phase 1 privacy-enclave MCP bridge.

This module exposes the sanitized, read-safe/staging-only surface of Proteus
to external MCP hosts (Antigravity, Codex, Hermes, Claude).  The design rule
is absolute: **no raw mailbox content ever crosses this boundary**.

Concretely, the router never returns:

* inbox subjects, snippets, senders, or message bodies,
* historical sent-mail bodies or recipients,
* the contact address book,
* learned rule text (global or per-recipient).

Everything that leaves the enclave is either a staged draft the user asked
for, an enum label, or an integer count.  Drafts are always staged as
``PENDING_REVIEW``.  Phase 2 adds a gated ``send-draft`` route that only acts
on an already-staged draft id according to the account's send policy, plus an
optional "Black Box" mode that hides subject/body text from the caller.

The router is mounted by :func:`backend.main.create_app` under
``/api/mcp``.  It deliberately reuses the existing backend pipeline
(``resolve_draft_context`` + ``QwenDrafter`` + ``ProfileStore``) rather than
re-implementing it, so the MCP surface cannot drift from the UI behaviour.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from backend.storage.database import transaction
from backend.automation.contact_resolver import ContactResolver
from backend.config import Settings
from backend.generation import DrafterUnavailable, QwenDrafter
from backend.schemas import ApproveAndLearnRequest, ApproveAndLearnResponse, DraftTweakRequest
from backend.storage import ChatSessionStore, ProfileStore
from backend.storage.account_manager import AccountInfo

#: Base URL used to build the workspace deep link handed back to the host agent.
WORKSPACE_BASE_URL = "http://127.0.0.1:8000"

#: Audience labels allowed to cross the enclave boundary.
VALID_AUDIENCES = ("1on1_private", "group_cc", "broadcast_bcc")

#: Confidence labels allowed to cross the enclave boundary.
VALID_CONFIDENCE = ("high", "medium", "low")

#: Minimum score for a cached inbox thread to count as a match for a query.
_THREAD_MATCH_FLOOR = 0.34

#: Two thread scores within this distance of each other are "tied" (ambiguous).
_THREAD_AMBIGUITY_MARGIN = 0.08

#: In-process guard preventing concurrent double-sends for the same staged draft.
_SEND_IN_FLIGHT_LOCK = threading.Lock()
_SEND_IN_FLIGHT: set[tuple[str, str]] = set()


# --------------------------------------------------------------------------- #
# Request / response models
# --------------------------------------------------------------------------- #
class _McpRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def sanitized(request):
            try:
                return await handler(request)
            except RequestValidationError:
                # FastAPI's default validation detail includes raw inputs.
                return JSONResponse(status_code=422, content={"detail": "Invalid MCP request."})

        return sanitized


class _StrictModel(BaseModel):
    """Base model that rejects unintended client fields."""

    model_config = ConfigDict(extra="forbid")


class McpDraftEmailRequest(_StrictModel):
    """Body for ``POST /api/mcp/draft-email``."""

    to: list[str] = Field(default_factory=list)
    instruction: str = Field(min_length=1)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject_hint: str | None = None


class McpDraftReplyRequest(_StrictModel):
    """Body for ``POST /api/mcp/draft-reply``."""

    thread_query: str = Field(min_length=1)
    reply_mode: str = "reply"
    instruction: str = Field(min_length=1)


class McpTweakDraftRequest(_StrictModel):
    """Body for ``POST /api/mcp/tweak-draft``."""

    draft_id: str = Field(min_length=1)
    instruction: str = Field(min_length=1)
    to: list[str] | None = None
    cc: list[str] | None = None
    bcc: list[str] | None = None


class McpManageDraftRequest(_StrictModel):
    """Body for ``POST /api/mcp/manage-draft``."""

    action: str
    draft_id: str | None = None


class McpSendDraftRequest(_StrictModel):
    """Body for ``POST /api/mcp/send-draft``.

    Deliberately accepts only a staged draft id and the confirmation flag:
    never raw subject, body, or recipient overrides.
    """

    draft_id: str = Field(min_length=1)
    confirm_send: StrictBool = False


class McpDraftResponse(_StrictModel):
    """The single sanitized draft schema returned by every drafting tool."""

    draft_id: str
    status: str = "PENDING_REVIEW"
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str | None = ""
    body: str | None = ""
    explainability: dict[str, Any] = Field(default_factory=dict)
    workspace_url: str = ""
    redacted: bool = False
    privacy_mode: str = "standard"


# --------------------------------------------------------------------------- #
# Sanitizer
# --------------------------------------------------------------------------- #
def _public_subject(envelope: dict[str, Any], subject: str) -> str:
    """Keep the mailbox thread title local, including on edits and receipts."""
    return "Re: [private]" if envelope.get("thread_id") or envelope.get("in_reply_to") else subject


def _sanitize_explainability(resolution_meta: dict[str, Any] | None) -> dict[str, Any]:
    """Reduce resolution metadata to counts and enum labels only.

    The upstream ``resolution_meta`` carries an ``explainability`` block with
    retrieved-example summaries, applied rule text, suppressed rule text, and
    free-form reasons.  None of that may leave the enclave, so this function
    rebuilds the payload from scratch using an explicit allow-list and only
    ever emits integers, booleans, and fixed enum strings.
    """
    meta = resolution_meta if isinstance(resolution_meta, dict) else {}
    explain = meta.get("explainability")
    explain = explain if isinstance(explain, dict) else {}

    audience = str(meta.get("audience_type") or explain.get("audience_type") or "")
    if audience not in VALID_AUDIENCES:
        audience = "1on1_private"

    confidence = meta.get("confidence")
    confidence = confidence if isinstance(confidence, dict) else {}
    level = str(explain.get("confidence_level") or confidence.get("level") or "")
    if level not in VALID_CONFIDENCE:
        level = "low"

    def _count(value: Any) -> int:
        if isinstance(value, bool):
            return 0
        try:
            number = int(value)
        except (TypeError, ValueError):
            return 0
        return max(0, number)

    return {
        "audience_type": audience,
        "confidence_level": level,
        "retrieved_examples_count": _count(
            explain.get("retrieved_examples_count", meta.get("examples_matched", 0))
        ),
        "recipient_rules_applied_count": _count(meta.get("recipient_rules_applied", 0)),
        "suppressed_rules_count": _count(meta.get("recipient_rules_suppressed", 0)),
        "default_style_used": bool(
            explain.get("default_style_used", meta.get("cold_start_fallback", False))
        ),
    }


class _McpError(Exception):
    """Internal signal carrying a privacy-safe error body.

    FastAPI wraps ``HTTPException`` details under ``{"detail": ...}``, but the
    MCP contract requires the error code and message at the top level.  Routes
    catch this and return the pre-built ``JSONResponse`` directly.
    """

    def __init__(self, response: JSONResponse) -> None:
        super().__init__("mcp error")
        self.response = response


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> list[str]:
    """Split a free-text query into lowercase word tokens."""
    return [token for token in re.findall(r"[a-z0-9]+", (text or "").lower()) if token]


def _score_thread(query_tokens: list[str], thread: dict[str, Any]) -> float:
    """Score one inbox thread summary against a tokenized query.

    Only sender identity and subject keywords contribute — snippet and body
    text are never inspected, so raw content cannot influence the score in a
    way that would later need to be surfaced.
    """
    if not query_tokens:
        return 0.0
    haystack = " ".join(
        [
            str(thread.get("latest_sender_name") or ""),
            str(thread.get("latest_sender_email") or ""),
            str(thread.get("subject") or ""),
        ]
    ).lower()
    if not haystack.strip():
        return 0.0
    hay_tokens = set(_tokenize(haystack))
    unique_query = set(query_tokens)
    hits = sum(1 for token in unique_query if token in hay_tokens)
    return hits / len(unique_query)


def _select_thread(threads: list[dict[str, Any]], query: str) -> tuple[dict[str, Any] | None, int]:
    """Pick the best matching thread summary.

    Returns ``(thread, match_count)``.  ``thread`` is ``None`` when nothing
    matched or when the top candidates were tied.  ``match_count`` is the
    number of threads that matched at all, which the caller uses to report
    ambiguity without revealing any content.
    """
    query_tokens = _tokenize(query)
    scored: list[tuple[float, dict[str, Any]]] = []
    for thread in threads:
        if not isinstance(thread, dict):
            continue
        score = _score_thread(query_tokens, thread)
        if score >= _THREAD_MATCH_FLOOR:
            scored.append((score, thread))
    if not scored:
        return None, 0
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best = scored[0]
    tied = [item for item in scored if best_score - item[0] <= _THREAD_AMBIGUITY_MARGIN]
    if len(tied) > 1:
        # Ambiguous: caller turns this into a 409 without leaking the threads.
        return None, len(tied)
    return best, len(scored)


# --------------------------------------------------------------------------- #
# Client configuration (read-only, zero secrets)
# --------------------------------------------------------------------------- #
def _find_skill_md() -> Path:
    """Locate ``mcp_server/SKILL.md`` for source and frozen (PyInstaller) runs."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "mcp_server" / "SKILL.md")
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "mcp_server" / "SKILL.md")
        candidates.append(exe_dir.parent / "mcp_server" / "SKILL.md")
    else:
        candidates.append(Path(__file__).resolve().parents[1] / "mcp_server" / "SKILL.md")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return candidates[0]


def build_mcp_client_config() -> dict[str, Any]:
    """Build the read-only MCP host config (no emails, tokens, or secrets)."""
    api_url = WORKSPACE_BASE_URL
    frozen = bool(getattr(sys, "frozen", False))
    repo_root = Path(__file__).resolve().parents[1]
    dist_exe = repo_root / "dist" / "Proteus" / "Proteus.exe"

    exe_path: Path | None = None
    if frozen:
        exe_path = Path(sys.executable).resolve()
    elif dist_exe.is_file():
        exe_path = dist_exe.resolve()

    if exe_path is not None:
        command = str(exe_path)
        args = ["--mcp"]
        server_config: dict[str, Any] = {
            "command": command,
            "args": args,
            "env": {"PROTEUS_API_URL": api_url},
        }
    else:
        command = sys.executable
        args = ["-m", "mcp_server.proteus_mcp"]
        server_config = {
            "command": command,
            "args": args,
            "env": {"PROTEUS_API_URL": api_url},
            "cwd": str(repo_root),
        }

    mcp_config_json = json.dumps(
        {"mcpServers": {"proteus": server_config}}, indent=2
    )
    skill_path = _find_skill_md()
    skill_content = (
        skill_path.read_text(encoding="utf-8") if skill_path.is_file() else ""
    )
    return {
        "command": command,
        "args": args,
        "env": {"PROTEUS_API_URL": api_url},
        "mcp_config_json": mcp_config_json,
        "skill_md_path": str(skill_path),
        "skill_md_content": skill_content,
    }


# --------------------------------------------------------------------------- #
# Router factory
# --------------------------------------------------------------------------- #
def create_mcp_router(
    *,
    account_ctx: Callable[..., tuple[AccountInfo | None, Settings]],
    account_manager: Any,
    runtime_settings: Settings,
    build_resolution_context: Callable[..., dict[str, Any]],
    revise_staged_draft: Callable[..., tuple[dict[str, Any], dict[str, Any] | None]],
    fallback_draft: Callable[..., str],
    first_name_from_email: Callable[[str | None], str],
    build_incoming_thread_context: Callable[..., str],
    resolve_reply_targets: Callable[..., dict[str, Any]],
    inbox_connector_for_account: Callable[[Settings], Any],
    approve_and_learn: Callable[[Settings, ApproveAndLearnRequest], ApproveAndLearnResponse],
) -> APIRouter:
    """Build the ``/api/mcp`` router.

    The callbacks are supplied by :func:`backend.main.create_app` so the MCP
    surface reuses the exact same account scoping, retrieval, resolution, and
    drafting pipeline as the HTTP UI — there is no second implementation to
    drift out of sync.
    """
    router = APIRouter(prefix="/api/mcp", tags=["mcp"], route_class=_McpRoute)

    def _require_account(
        ctx: tuple[AccountInfo | None, Settings],
    ) -> tuple[AccountInfo, Settings]:
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(
                status_code=400,
                detail="X-Account-ID header is required for MCP operations.",
            )
        return account, acc_settings

    def _error(status_code: int, error: str, message: str, **extra: Any) -> JSONResponse:
        """Build a privacy-safe error body.

        Error bodies carry only a stable code and a static message; no thread,
        contact, or rule detail is ever attached.
        """
        payload: dict[str, Any] = {"error": error, "message": message}
        payload.update(extra)
        return JSONResponse(status_code=status_code, content=payload)

    def _resolve_recipients(
        acc_settings: Settings,
        to: list[str],
        cc: list[str],
        bcc: list[str],
    ) -> tuple[list[str], list[str], list[str]]:
        """Resolve contact names to addresses through the local registry.

        An ambiguous name is rejected outright; the contact list is never
        echoed back to the caller.
        """
        store = ProfileStore(acc_settings)
        resolver = ContactResolver(acc_settings.contacts_path)
        try:
            if resolver.is_empty():
                resolver.rebuild_from_emails(store.load_cleaned_emails())
        except Exception:
            pass

        def _resolve_all(names: Iterable[str]) -> list[str]:
            resolved: list[str] = []
            for name in names:
                cleaned = str(name or "").strip()
                if not cleaned:
                    continue
                resolution = resolver.resolve(cleaned)
                if resolution.status == "MATCHED" and resolution.matched is not None:
                    email = resolution.matched.email
                    if email and email not in resolved:
                        resolved.append(email)
                    continue
                if resolution.candidates:
                    raise _McpError(
                        _error(
                            409,
                            "AMBIGUOUS_RECIPIENT",
                            "Multiple local contacts match; provide an email address.",
                        )
                    )
                raise _McpError(
                    _error(
                        404,
                        "UNKNOWN_RECIPIENT",
                        "No local contact matched; provide an email address.",
                    )
                )
            return resolved

        return _resolve_all(to), _resolve_all(cc), _resolve_all(bcc)

    def _workspace_url(draft_id: str) -> str:
        return f"{WORKSPACE_BASE_URL}/workspace?draft_id={draft_id}"

    def _privacy_mode(store: ProfileStore) -> tuple[str, bool]:
        """Return ``(privacy_mode, redacted)`` for this account's MCP settings."""
        settings_row = store.get_mcp_settings()
        black_box = bool(settings_row.get("black_box_mode"))
        return ("black_box" if black_box else "standard"), black_box

    def _stage_draft(
        *,
        store: ProfileStore,
        acc_settings: Settings,
        profile_id: str,
        envelope: dict[str, Any],
        body: str,
        audience_type: str,
        resolution_meta: dict[str, Any],
        recipient_profiles: dict[str, Any],
    ) -> str:
        """Persist a draft into ``pending_drafts`` (schema owned by ProfileStore)."""
        draft_id = str(uuid.uuid4())
        with transaction(acc_settings.sqlite_path) as connection:
            connection.execute(
                """
                INSERT INTO pending_drafts (draft_id, profile_id, request_json, draft, created_at,
                                           recipient_profiles_json, audience_type, resolution_meta_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    profile_id,
                    json.dumps(envelope),
                    body,
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(recipient_profiles),
                    audience_type,
                    json.dumps(resolution_meta),
                ),
            )
        store.record_pilot_event(
            "draft_generated", audience_type=audience_type, draft_id=draft_id
        )
        return draft_id

    def _finalize_draft(
        *,
        store: ProfileStore,
        acc_settings: Settings,
        account_id: str,
        profile_id: str,
        to: list[str],
        cc: list[str],
        bcc: list[str],
        subject: str,
        body: str,
        envelope: dict[str, Any],
        audience_type: str,
        resolution_meta: dict[str, Any],
        recipient_profiles: dict[str, Any],
        tool_name: str,
    ) -> McpDraftResponse:
        """Stage a draft, mirror its workspace card, and build the sanitized response."""
        draft_id = _stage_draft(
            store=store,
            acc_settings=acc_settings,
            profile_id=profile_id,
            envelope=envelope,
            body=body,
            audience_type=audience_type,
            resolution_meta=resolution_meta,
            recipient_profiles={
                key: value.model_dump(mode="json")
                for key, value in recipient_profiles.items()
            },
        )
        sessions = ChatSessionStore(acc_settings.chat_sessions_path)
        session = sessions.create_session(account_id, title=subject or "MCP draft")
        sessions.upsert_draft_card(
            session_id=session["session_id"],
            to=to,
            cc=cc,
            bcc=bcc,
            subject=subject,
            body=body,
            status="PENDING_REVIEW",
            draft_id=draft_id,
            audience_type=audience_type,
            resolution_meta=resolution_meta,
        )
        privacy_mode, redacted = _privacy_mode(store)
        store.record_mcp_audit(
            tool_name=tool_name,
            outcome="staged",
            draft_id=draft_id,
            action="draft",
            audience_type=audience_type,
            recipient_count=len(to) + len(cc) + len(bcc),
            privacy_mode=privacy_mode,
        )
        return McpDraftResponse(
            draft_id=draft_id,
            status="PENDING_REVIEW",
            to=[] if redacted else to,
            cc=[] if redacted else cc,
            bcc=[] if redacted else bcc,
            subject=None if redacted else _public_subject(envelope, subject),
            body=None if redacted else body,
            explainability=_sanitize_explainability(resolution_meta),
            workspace_url=_workspace_url(draft_id),
            redacted=redacted,
            privacy_mode=privacy_mode,
        )

    def _load_local_threads(
        acc_settings: Settings, store: ProfileStore
    ) -> tuple[list[dict[str, Any]], str]:
        """Return ``(threads, kind)`` from cache, refreshing read-only if empty.

        ``kind`` is ``"unavailable"`` when the cache is empty and the mailbox
        connector fails, so callers emit 503 instead of inviting enumeration
        with a false 404 ``NO_MATCHING_THREAD``.
        """
        cached = store.load_inbox_threads_cache(limit=50)
        if cached:
            return cached, "ok"
        try:
            connector = inbox_connector_for_account(acc_settings)
            raw = connector.fetch_inbox_threads(limit=50)
        except Exception:
            return [], "unavailable"
        if raw:
            store.save_inbox_threads_cache(raw)
        return list(raw or []), "ok"

    def _load_thread_detail(
        acc_settings: Settings, thread_id: str
    ) -> tuple[dict[str, Any] | None, str]:
        """Fetch one thread's messages read-only (never marks anything read).

        Returns ``(detail, kind)`` where ``kind`` is ``"missing"`` when the
        thread genuinely does not exist and ``"unavailable"`` when the mailbox
        could not be read.  The distinction matters: reporting an infrastructure
        failure as "no match" would push a host agent to keep probing with
        different queries, which is exactly the enumeration the enclave is
        meant to prevent.
        """
        if not thread_id:
            return None, "missing"
        try:
            connector = inbox_connector_for_account(acc_settings)
            detail = connector.fetch_thread_messages(thread_id)
        except Exception:
            return None, "unavailable"
        if detail is None:
            return None, "missing"
        return detail, "ok"

    def _recipient_profile_map(
        store: ProfileStore, emails: list[str]
    ) -> dict[str, Any]:
        """Map recipients to their local recipient profiles (no rule text)."""
        profiles: dict[str, Any] = {}
        for email in emails:
            if not email:
                continue
            recipient_profile = store.get_recipient_profile(email)
            if recipient_profile is not None:
                profiles[email.lower()] = recipient_profile
        return profiles

    # ---------------------------------------------------------------- routes --
    @router.post("/draft-email", response_model=McpDraftResponse)
    def draft_email(
        request: McpDraftEmailRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> McpDraftResponse | JSONResponse:
        """Stage a new personalized draft. Never sends."""
        account, acc_settings = _require_account(ctx)
        store = ProfileStore(acc_settings)
        profile = store.load_profile()
        if profile is None:
            raise HTTPException(
                status_code=404,
                detail="No sender style profile is available yet; finish onboarding first.",
            )

        try:
            to_emails, cc_emails, bcc_emails = _resolve_recipients(
                acc_settings, request.to, request.cc, request.bcc
            )
        except _McpError as exc:
            return exc.response
        if not to_emails:
            raise HTTPException(
                status_code=422, detail="At least one resolved To recipient is required."
            )

        account_id = account.account_id or "unknown"
        context = build_resolution_context(
            acc_settings,
            account_id,
            to_emails,
            cc_emails,
            bcc_emails,
            store,
            query_text=request.instruction,
            current_instructions=request.instruction,
        )
        audience_type = str(context["audience_type"])
        resolution_meta = dict(context["resolution_meta"])

        recipient_profiles = _recipient_profile_map(store, to_emails + cc_emails)
        subject = str(request.subject_hint or "").strip()
        try:
            body = QwenDrafter(acc_settings).generate_draft(
                profile=profile,
                cleaned_emails=store.load_cleaned_emails(),
                intent_bullets=request.instruction,
                recipient_email=to_emails[0],
                incoming_context=None,
                cc_recipients=cc_emails,
                bcc_recipients=bcc_emails,
                recipient_profiles=recipient_profiles,
                context=context,
                author_display_name=account.display_name or "",
            )
        except DrafterUnavailable:
            body = fallback_draft(
                profile, first_name_from_email(to_emails[0]), request.instruction
            )

        envelope = {
            "to": to_emails,
            "cc": cc_emails,
            "bcc": bcc_emails,
            "subject": subject,
            "intent_bullets": request.instruction,
            "provider": account.provider,
            "thread_id": None,
            "in_reply_to": None,
            "references": [],
            "audience_type": audience_type,
            "resolution_meta": resolution_meta,
        }
        return _finalize_draft(
            store=store,
            acc_settings=acc_settings,
            account_id=account_id,
            profile_id=profile.profile_id,
            to=to_emails,
            cc=cc_emails,
            bcc=bcc_emails,
            subject=subject,
            body=body,
            envelope=envelope,
            audience_type=audience_type,
            resolution_meta=resolution_meta,
            recipient_profiles=recipient_profiles,
            tool_name="draft-email",
        )

    @router.post("/draft-reply", response_model=McpDraftResponse)
    def draft_reply(
        request: McpDraftReplyRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> McpDraftResponse | JSONResponse:
        """Stage a reply to a locally-matched inbox thread. Never sends."""
        account, acc_settings = _require_account(ctx)
        store = ProfileStore(acc_settings)
        profile = store.load_profile()
        if profile is None:
            raise HTTPException(
                status_code=404,
                detail="No sender style profile is available yet; finish onboarding first.",
            )
        if request.reply_mode not in ("reply", "reply_all"):
            raise HTTPException(
                status_code=422, detail="reply_mode must be 'reply' or 'reply_all'."
            )

        account_id = account.account_id or "unknown"
        threads, threads_kind = _load_local_threads(acc_settings, store)
        if threads_kind == "unavailable":
            return _error(
                503,
                "INBOX_UNAVAILABLE",
                "The local inbox could not be read; try again shortly.",
            )
        thread, match_count = _select_thread(threads, request.thread_query)
        if thread is None:
            if match_count > 1:
                return _error(
                    409,
                    "AMBIGUOUS_THREAD",
                    "Multiple threads matched; specify sender or topic more precisely.",
                    match_count=match_count,
                )
            return _error(
                404, "NO_MATCHING_THREAD", "No local inbox thread matched that query."
            )

        thread_id = str(thread.get("thread_id") or "")
        detail, detail_kind = _load_thread_detail(acc_settings, thread_id)
        if detail_kind == "unavailable":
            return _error(
                503,
                "INBOX_UNAVAILABLE",
                "The local inbox could not be read; try again shortly.",
            )
        if not detail or not detail.get("messages"):
            return _error(
                404, "NO_MATCHING_THREAD", "No local inbox thread matched that query."
            )

        messages = detail["messages"]
        resolved = resolve_reply_targets(
            messages=messages,
            thread_subject=str(detail.get("subject") or thread.get("subject") or ""),
            self_email=account.email,
            reply_mode=request.reply_mode,
        )
        to_emails = list(resolved["to"])
        cc_emails = list(resolved["cc"])
        if not to_emails:
            raise HTTPException(
                status_code=422,
                detail="Could not resolve an external recipient to reply to.",
            )
        subject = str(resolved["subject"])

        context = build_resolution_context(
            acc_settings,
            account_id,
            to_emails,
            cc_emails,
            [],
            store,
            query_text=f"{subject} {request.instruction}".strip(),
            current_instructions=request.instruction,
        )
        audience_type = str(context["audience_type"])
        resolution_meta = dict(context["resolution_meta"])

        recipient_profiles = _recipient_profile_map(store, to_emails + cc_emails)
        try:
            body = QwenDrafter(acc_settings).generate_draft(
                profile=profile,
                cleaned_emails=store.load_cleaned_emails(),
                intent_bullets=request.instruction,
                recipient_email=to_emails[0],
                incoming_context=build_incoming_thread_context(messages),
                cc_recipients=cc_emails,
                bcc_recipients=[],
                recipient_profiles=recipient_profiles,
                context=context,
                author_display_name=account.display_name or "",
            )
        except DrafterUnavailable:
            body = fallback_draft(
                profile, first_name_from_email(to_emails[0]), request.instruction
            )

        envelope = {
            "to": to_emails,
            "cc": cc_emails,
            "bcc": [],
            "subject": subject,
            "intent_bullets": request.instruction,
            "provider": account.provider,
            "thread_id": thread_id,
            "in_reply_to": resolved["in_reply_to"],
            "references": list(resolved["references"]),
            "reply_mode": request.reply_mode,
            "audience_type": audience_type,
            "resolution_meta": resolution_meta,
        }
        return _finalize_draft(
            store=store,
            acc_settings=acc_settings,
            account_id=account_id,
            profile_id=profile.profile_id,
            to=to_emails,
            cc=cc_emails,
            bcc=[],
            subject=subject,
            body=body,
            envelope=envelope,
            audience_type=audience_type,
            resolution_meta=resolution_meta,
            recipient_profiles=recipient_profiles,
            tool_name="draft-reply",
        )

    @router.post("/tweak-draft", response_model=McpDraftResponse)
    def tweak_draft(
        request: McpTweakDraftRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> McpDraftResponse | JSONResponse:
        """Revise a staged draft and recompute its audience. Never sends."""
        account, acc_settings = _require_account(ctx)
        account_id = account.account_id or "unknown"
        store = ProfileStore(acc_settings)
        pending = store.load_pending_draft(request.draft_id)
        if pending is None:
            return _error(
                404, "DRAFT_NOT_FOUND", "Staged draft not found for this account."
            )
        envelope = dict(pending.get("request") or {})

        # New recipients may be names or addresses; resolve them the same way
        # draft-email does.  Omitted fields keep the staged envelope's values.
        try:
            if request.to is not None:
                to_emails, _, _ = _resolve_recipients(acc_settings, request.to, [], [])
            else:
                to_emails = [str(item) for item in (envelope.get("to") or [])]
            if request.cc is not None:
                _, cc_emails, _ = _resolve_recipients(acc_settings, [], request.cc, [])
            else:
                cc_emails = [str(item) for item in (envelope.get("cc") or [])]
            if request.bcc is not None:
                _, _, bcc_emails = _resolve_recipients(acc_settings, [], [], request.bcc)
            else:
                bcc_emails = [str(item) for item in (envelope.get("bcc") or [])]
        except _McpError as exc:
            return exc.response
        subject = str(envelope.get("subject") or "")

        revised, _card = revise_staged_draft(
            acc_settings,
            DraftTweakRequest(
                draft_id=request.draft_id,
                tweak_instruction=request.instruction,
                current_to=to_emails,
                current_cc=cc_emails,
                current_bcc=bcc_emails,
                current_subject=subject,
                current_body=str(pending.get("draft") or ""),
            ),
            account_id,
        )
        resolution_meta = dict(revised.get("resolution_meta") or {})
        audience_type = str(revised.get("audience_type") or "1on1_private")
        privacy_mode, redacted = _privacy_mode(store)
        revised_subject = str(revised.get("subject") or subject)
        revised_body = str(revised.get("body") or "")
        store.record_mcp_audit(
            tool_name="tweak-draft",
            outcome="tweaked",
            draft_id=request.draft_id,
            action="tweak",
            audience_type=audience_type,
            recipient_count=len(to_emails) + len(cc_emails) + len(bcc_emails),
            privacy_mode=privacy_mode,
        )
        return McpDraftResponse(
            draft_id=request.draft_id,
            status="PENDING_REVIEW",
            to=[] if redacted else to_emails,
            cc=[] if redacted else cc_emails,
            bcc=[] if redacted else bcc_emails,
            subject=None if redacted else _public_subject(envelope, revised_subject),
            body=None if redacted else revised_body,
            explainability=_sanitize_explainability(resolution_meta),
            workspace_url=_workspace_url(request.draft_id),
            redacted=redacted,
            privacy_mode=privacy_mode,
        )

    @router.post("/manage-draft", response_model=None)
    def manage_draft(
        request: McpManageDraftRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> dict[str, Any] | JSONResponse:
        """Report local health, or discard a staged draft. Never sends."""
        if request.action == "status":
            _, acc_settings = ctx
            accounts = [
                {
                    "account_id": item.account_id,
                    "provider": item.provider,
                    "label": ("" if "@" in (item.display_name or "") else (item.display_name or "").strip())
                    or f"{str(item.provider).title()} ({item.account_id[:6]})",
                }
                for item in account_manager.list_accounts()
            ]
            return {
                "healthy": True,
                "model": acc_settings.model_name or runtime_settings.model_name,
                "accounts": accounts,
            }
        _, acc_settings = _require_account(ctx)
        if request.action == "discard":
            if not request.draft_id:
                raise HTTPException(
                    status_code=422, detail="draft_id is required to discard a draft."
                )
            store = ProfileStore(acc_settings)
            pending = store.load_pending_draft(request.draft_id)
            if pending is None:
                return _error(
                    404, "DRAFT_NOT_FOUND", "Staged draft not found for this account."
                )
            store.record_pilot_event(
                "draft_discarded",
                audience_type=str(pending.get("audience_type") or "1on1_private"),
                draft_id=request.draft_id,
            )
            store.delete_pending_draft(request.draft_id)
            ChatSessionStore(
                acc_settings.chat_sessions_path
            ).delete_draft_card_by_draft_id(request.draft_id)
            envelope = dict(pending.get("request") or {})
            privacy_mode, _ = _privacy_mode(store)
            store.record_mcp_audit(
                tool_name="manage-draft",
                outcome="discarded",
                draft_id=request.draft_id,
                action="discard",
                audience_type=str(pending.get("audience_type") or "1on1_private"),
                recipient_count=len(envelope.get("to") or [])
                + len(envelope.get("cc") or [])
                + len(envelope.get("bcc") or []),
                privacy_mode=privacy_mode,
            )
            return {"discarded": True, "draft_id": request.draft_id}
        raise HTTPException(
            status_code=422, detail="action must be 'status' or 'discard'."
        )

    @router.post("/send-draft", response_model=None)
    def send_draft(
        request: McpSendDraftRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> dict[str, Any] | JSONResponse:
        """Send an already-staged draft according to the account's send policy.

        The body can only name a staged ``draft_id`` and set ``confirm_send``;
        raw subject/body/recipient overrides are rejected at the schema edge.
        """
        _, acc_settings = _require_account(ctx)
        store = ProfileStore(acc_settings)
        settings_row = store.get_mcp_settings()
        send_policy = str(settings_row.get("send_policy") or "stage_only")
        privacy_mode, redacted = _privacy_mode(store)
        pending = store.load_pending_draft(request.draft_id)
        if pending is None:
            return _error(
                404, "DRAFT_NOT_FOUND", "Staged draft not found for this account."
            )
        envelope = dict(pending.get("request") or {})
        to_emails = [str(item) for item in (envelope.get("to") or [])]
        cc_emails = [str(item) for item in (envelope.get("cc") or [])]
        bcc_emails = [str(item) for item in (envelope.get("bcc") or [])]
        audience_type = str(
            pending.get("audience_type")
            or envelope.get("audience_type")
            or "1on1_private"
        )
        recipient_count = len(to_emails) + len(cc_emails) + len(bcc_emails)
        workspace_url = _workspace_url(request.draft_id)
        subject = str(envelope.get("subject") or "")
        body = str(pending.get("draft") or "")

        def _audit(outcome: str) -> None:
            store.record_mcp_audit(
                tool_name="send-draft",
                outcome=outcome,
                draft_id=request.draft_id,
                action="send",
                audience_type=audience_type,
                recipient_count=recipient_count,
                privacy_mode=privacy_mode,
            )

        if not request.confirm_send:
            _audit("confirmation_required")
            return {
                "status": "CONFIRMATION_REQUIRED",
                "draft_id": request.draft_id,
                "send_policy": send_policy,
                "privacy_mode": privacy_mode,
                "redacted": redacted,
                "workspace_url": workspace_url,
                "message": "Set confirm_send=true after explicit user approval.",
            }

        if send_policy == "stage_only":
            _audit("needs_approval")
            return {
                "status": "NEEDS_USER_APPROVAL",
                "draft_id": request.draft_id,
                "send_policy": send_policy,
                "privacy_mode": privacy_mode,
                "redacted": redacted,
                "workspace_url": workspace_url,
                "message": (
                    "Account is in Stage-Only mode. Open workspace_url to review and send."
                ),
            }
        elif send_policy == "approved_contacts":
            all_recipients = to_emails + cc_emails + bcc_emails
            all_approved = bool(all_recipients) and all(
                store.is_recipient_approved(email) for email in all_recipients
            )
            if not all_approved:
                _audit("needs_approval")
                return {
                    "status": "NEEDS_USER_APPROVAL",
                    "draft_id": request.draft_id,
                    "send_policy": send_policy,
                    "privacy_mode": privacy_mode,
                    "redacted": redacted,
                    "workspace_url": workspace_url,
                    "message": (
                        "One or more recipients are not approved contacts. "
                        "Open workspace_url to review and send."
                    ),
                }
        elif send_policy != "full_auto":
            _audit("needs_approval")
            return {
                "status": "NEEDS_USER_APPROVAL",
                "draft_id": request.draft_id,
                "send_policy": send_policy,
                "privacy_mode": privacy_mode,
                "redacted": redacted,
                "workspace_url": workspace_url,
                "message": (
                    "Send policy does not allow automatic send. "
                    "Open workspace_url to review and send."
                ),
            }

        send_key = (str(acc_settings.sqlite_path), request.draft_id)
        with _SEND_IN_FLIGHT_LOCK:
            if send_key in _SEND_IN_FLIGHT:
                _audit("blocked")
                return _error(
                    409,
                    "SEND_IN_PROGRESS",
                    "This draft is already being sent.",
                    workspace_url=workspace_url,
                )
            _SEND_IN_FLIGHT.add(send_key)

        try:
            try:
                approval = ApproveAndLearnRequest(
                    draft_id=request.draft_id,
                    final_subject=subject,
                    final_body=body,
                )
                # The shared learner reloads the draft. Reject a concurrent retarget.
                approval._checked_envelope = envelope
                result = approve_and_learn(acc_settings, approval)
            except Exception:
                _audit("blocked")
                return _error(
                    502,
                    "SEND_FAILED",
                    "The local mail connector could not send this draft.",
                    workspace_url=workspace_url,
                )
            if getattr(result, "status", "") != "SENT":
                _audit("blocked")
                return _error(
                    502,
                    "SEND_FAILED",
                    "The local mail connector could not send this draft.",
                    workspace_url=workspace_url,
                )
            store.delete_pending_draft(request.draft_id)
        finally:
            with _SEND_IN_FLIGHT_LOCK:
                _SEND_IN_FLIGHT.discard(send_key)

        _audit("sent")
        sent_at = datetime.now(timezone.utc).isoformat()
        if redacted:
            receipt: dict[str, Any] = {
                "recipient_count": recipient_count,
                "subject": None,
                "body": None,
            }
        else:
            receipt = {
                "to": to_emails,
                "cc": cc_emails,
                "bcc": bcc_emails,
                "subject": _public_subject(envelope, subject),
                "body": body,
            }
        return {
            "status": "SENT",
            "draft_id": request.draft_id,
            "sent_at": sent_at,
            "receipt": receipt,
            "privacy_mode": privacy_mode,
            "redacted": redacted,
            "workspace_url": workspace_url,
        }

    return router


__all__ = [
    "create_mcp_router",
    "build_mcp_client_config",
    "_sanitize_explainability",
    "McpDraftResponse",
    "McpSendDraftRequest",
]
