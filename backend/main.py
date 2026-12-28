"""FastAPI entrypoint for the local-first email personalization backend."""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Annotated, Any, cast
from urllib.parse import unquote

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

SPA_NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}

from backend.storage.database import transaction
from backend.automation import Dispatcher, StyleLearner
from backend.automation.contact_resolver import Contact, ContactResolver
from backend.config import Settings
from mcp_server.version import VERSION
from backend.auth import (
    build_outlook_auth_url,
    build_zoho_auth_url,
    exchange_outlook_code,
    exchange_zoho_code,
    fetch_microsoft_user_info,
    fetch_zoho_user_info,
    generate_pkce_pair,
    load_outlook_oauth_config,
    load_zoho_oauth_config,
    save_outlook_oauth_config,
    save_outlook_tokens,
    save_zoho_oauth_config,
    save_zoho_tokens,
)
from backend.connectors import (
    ConnectorError,
    GmailAppPasswordConnector,
    GmailConnector,
    ImapConnector,
    LocalMailFileConnector,
    OutlookConnector,
    OutlookGraphConnector,
    ZohoMailConnector,
    ZohoOAuthConnector,
    get_connector_for_account,
)
from backend.generation import (
    DrafterUnavailable,
    QwenDrafter,
    classify_audience,
    resolve_draft_context,
)
from backend.connectors.gmail_connector import GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE
from backend.ingestion.initial_sync import start_initial_sync
from backend.mcp_bridge import build_mcp_client_config, create_mcp_router
from backend.processing import clean_raw_email, compute_stylometry
from backend.profiler import ProfilerUnavailable, QwenStyleProfiler
from backend.retrieval import LanceDBVectorStore, LocalEmbedder
from backend.schemas import (
    AccountListResponse,
    AccountSwitchRequest,
    ApproveAndLearnRequest,
    ApproveAndLearnResponse,
    BuildProfileRequest,
    ChatSessionCreateRequest,
    ChatSessionDetailResponse,
    ChatSessionListResponse,
    ChatSessionRenameRequest,
    ChatSessionSummary,
    ChatTurnRequest,
    ChatTurnResponse,
    ContactResolution,
    CorpusStatistics,
    DEFAULT_DRAFT_PROFILE_ID,
    GlobalStyleCard,
    StylometryMetrics,
    DispatchRequest,
    DispatchResponse,
    DraftRequest,
    DraftResponse,
    DraftDeleteResponse,
    DraftReplyRequest,
    DraftReplyResponse,
    DraftTweakRequest,
    DraftTweakResponse,
    DraftUpdateRequest,
    DraftUpdateResponse,
    GoogleAuthStartResponse,
    GoogleOAuthCredentialsStatus,
    GoogleOAuthCredentialsUpload,
    IdentityLoginRequest,
    InboxThreadDetailResponse,
    InboxThreadListResponse,
    InboxThreadMessage,
    InboxThreadSummary,
    InitialSyncStatusResponse,
    ConnectAppPasswordRequest,
    ConnectZohoRequest,
    MailboxConnectResponse,
    McpAuditEntry,
    McpAuditListResponse,
    McpSettingsResponse,
    McpSettingsUpdateRequest,
    OnboardingRequest,
    OutlookAuthStartResponse,
    OutlookOAuthConfigureRequest,
    OutlookOAuthStatusResponse,
    ZohoAuthStartResponse,
    ZohoOAuthConfigureRequest,
    ZohoOAuthStatusResponse,
    OnboardingStatus,
    OutboundEmailRequest,
    PilotMetricsResponse,
    ProfileRecipientRulesResponse,
    ProfileRuleForgetResponse,
    ProfileRuleResponse,
    ProfileRuleUpdateRequest,
    RawSentEmail,
    ReindexRequest,
    ReindexResponse,
    RetrieveRequest,
    RetrieveResponse,
    RetrievedExample,
    SendReceipt,
    SessionPinRequest,
    StagedDraftDetailResponse,
    UserStyleProfile,
)
from backend.storage import (
    AccountInfo,
    AccountManager,
    ChatSessionStore,
    ProfileStore,
    protect_secret,
    reveal_secret,
)

# Demo accounts created (and seeded) by the demo-seed endpoint.
DEMO_ACCOUNTS = [
    {"email": "sam@cloudscale.io", "display_name": "Sam Carter"},
    {"email": "chirag@expano.in", "display_name": "Chirag Sharma"},
]

# --- Natural-language intent parsing (qwen3:8b, think=True, structured JSON) -
_CHAT_INTENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "action",
        "to_names",
        "cc_names",
        "bcc_names",
        "subject_hint",
        "intent_bullets",
    ],
    "properties": {
        "action": {"type": "string", "enum": ["send", "reply", "forward", "draft"]},
        "to_names": {"type": "array", "items": {"type": "string"}},
        "cc_names": {"type": "array", "items": {"type": "string"}},
        "bcc_names": {"type": "array", "items": {"type": "string"}},
        "subject_hint": {"type": "string"},
        "intent_bullets": {"type": "string"},
    },
}

_CHAT_INTENT_SYSTEM = """You are an email intent parser for a personal email assistant.
Parse the user's natural-language request into STRICT JSON with exactly these fields:
- action: one of send, reply, forward, draft
- to_names: list of primary recipient names or email addresses mentioned for the To field
- cc_names: list of names/addresses explicitly for Cc
- bcc_names: list of names/addresses explicitly for Bcc
- subject_hint: a short subject line if the user implies one, else an empty string
- intent_bullets: a bulleted (- prefixed, newline separated) list of the concrete points the email must cover
Only use recipients actually mentioned. Never invent recipients or addresses. Return ONLY the JSON object."""

_NAME_RE = re.compile(r"\b([A-Z][a-zA-Z'\-]+(?:\s+[A-Z][a-zA-Z'\-]+)?)\b")
_EMAIL_RE = re.compile(r"[\w.+\-]+@[\w.\-]+\.\w+")

# Capitalized tokens that commonly begin a request but are not recipient names.
_NAME_STOPWORDS = {
    "email", "send", "message", "write", "draft", "reply", "forward", "subject",
    "hi", "hello", "hey", "dear", "please", "the", "and", "that", "them", "cc", "bcc", "to",
}


def _normalize_intent(data: Any) -> dict[str, Any] | None:
    """Coerce a raw LLM JSON payload into the canonical intent dict."""
    if not isinstance(data, dict):
        return None

    def _as_list(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [value.strip()] if value.strip() else []
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return []

    action = str(data.get("action", "send")).strip().lower()
    if action not in ("send", "reply", "forward", "draft"):
        action = "send"
    return {
        "action": action,
        "to_names": _as_list(data.get("to_names")),
        "cc_names": _as_list(data.get("cc_names")),
        "bcc_names": _as_list(data.get("bcc_names")),
        "subject_hint": str(data.get("subject_hint") or "").strip(),
        "intent_bullets": str(data.get("intent_bullets") or "").strip(),
    }


def _extract_field_names(text: str, marker: str) -> list[str]:
    """Pull names/addresses following a ``to|cc|bcc`` marker out of free text."""
    match = re.search(rf"\b{marker}\b\s*[:\-]?\s*(.+)", text, re.IGNORECASE)
    if not match:
        return []
    chunk = match.group(1)
    chunk = re.split(r"\b(?:cc|bcc|to|subject)\b\s*[:\-]", chunk, maxsplit=1, flags=re.IGNORECASE)[0]
    chunk = re.split(r"[.;\n]", chunk)[0]
    found = _EMAIL_RE.findall(chunk)
    found += [m.group(1).strip() for m in _NAME_RE.finditer(chunk)]
    seen: set[str] = set()
    result: list[str] = []
    for name in found:
        key = name.lower()
        if key and key not in seen and key not in _NAME_STOPWORDS:
            seen.add(key)
            result.append(name)
    return result


def _build_contact_gazetteer(resolver: Any) -> dict[str, list[str]]:
    """Map lowercase name tokens to the canonical contact names that contain them.

    The deterministic fallback parser uses this so it recognises the contacts a
    user types regardless of case (``manu`` as well as ``Manu``). A token shared
    by two contacts keeps both names, which lets the resolver report ambiguity.
    """
    gazetteer: dict[str, list[str]] = {}
    try:
        contacts = resolver.list_contacts()
    except Exception:
        return gazetteer
    for contact in contacts:
        canonical = (contact.full_name or contact.email or "").strip()
        if not canonical:
            continue
        forms = {
            (contact.full_name or "").strip().lower(),
            (contact.first_name or "").strip().lower(),
            (contact.last_name or "").strip().lower(),
            " ".join(p for p in (contact.first_name, contact.last_name) if p).strip().lower(),
        }
        tokens: set[str] = set()
        for form in forms:
            if len(form) >= 3:
                tokens.add(form)
            for token in re.split(r"[\s._\-+@]+", form):
                if len(token) >= 3 and not token.isdigit():
                    tokens.add(token)
        for token in tokens:
            bucket = gazetteer.setdefault(token, [])
            if canonical not in bucket:
                bucket.append(canonical)
    return gazetteer


def _gazetteer_field_split(
    lowered_text: str, gazetteer: dict[str, list[str]]
) -> dict[str, list[str]]:
    """Assign mentioned contacts to to/cc/bcc via the first marker of each kind.

    Only the first ``to``/``cc``/``bcc`` keyword is treated as a field marker, so
    phrasing such as "cc attached to Jatin" does not re-open the To field.
    """
    marker_positions: list[tuple[int, str]] = []
    for keyword in ("to", "cc", "bcc"):
        match = re.search(rf"\b{keyword}\b", lowered_text)
        if match:
            marker_positions.append((match.start(), keyword))
    marker_positions.sort()

    def field_for(position: int) -> str:
        field = "to"
        for marker_start, keyword in marker_positions:
            if marker_start <= position:
                field = keyword
            else:
                break
        return field

    buckets: dict[str, list[str]] = {"to": [], "cc": [], "bcc": []}
    for match in re.finditer(r"[a-z0-9']+", lowered_text):
        names = gazetteer.get(match.group(0))
        if not names:
            continue
        # Ambiguous token -> keep the bare query so the resolver asks the user.
        value = names[0] if len(names) == 1 else match.group(0)
        bucket = buckets[field_for(match.start())]
        if value not in bucket:
            bucket.append(value)
    return buckets


def _heuristic_intent(user_message: str, gazetteer: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Deterministic fallback parser used when the local model is unavailable."""
    text = (user_message or "").strip()
    lowered = text.lower()
    action = "send"
    for candidate in ("reply", "forward", "draft"):
        if re.search(rf"\b{candidate}\b", lowered):
            action = candidate
            break

    to_names: list[str] = []
    cc_names: list[str] = []
    bcc_names: list[str] = []
    if gazetteer:
        split = _gazetteer_field_split(lowered, gazetteer)
        to_names, cc_names, bcc_names = split["to"], split["cc"], split["bcc"]

    if not (to_names or cc_names or bcc_names):
        bcc_names = _extract_field_names(text, "bcc")
        cc_names = _extract_field_names(text, "cc")
        to_names = _extract_field_names(text, "to")
    if not (to_names or cc_names or bcc_names):
        to_names = [
            m.group(1).strip()
            for m in _NAME_RE.finditer(text)
            if m.group(1).strip().lower() not in _NAME_STOPWORDS
        ][:1]

    # Fallback: extract bare email addresses from the message if no recipients found
    if not (to_names or cc_names or bcc_names):
        email_matches = _EMAIL_RE.findall(text)
        for email in email_matches:
            # Clean up any angle brackets
            clean_email = email.strip("<>").lower()
            if clean_email and clean_email not in to_names:
                to_names.append(clean_email)

    subject_match = re.search(r"subject[:\s]+([^\n]+)", text, re.IGNORECASE)
    subject_hint = subject_match.group(1).strip().strip("\"'") if subject_match else ""

    bullets = [
        line.strip().lstrip("-•* \t")
        for line in text.splitlines()
        if line.strip().startswith(("-", "•", "*"))
    ]
    intent_bullets = "\n".join(f"- {b}" for b in bullets) if bullets else text

    return {
        "action": action,
        "to_names": to_names,
        "cc_names": cc_names,
        "bcc_names": bcc_names,
        "subject_hint": subject_hint,
        "intent_bullets": intent_bullets,
    }


def _parse_chat_intent(
    settings: Settings,
    user_message: str,
    contact_names: list[str],
    gazetteer: dict[str, list[str]] | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse a natural-language turn with qwen3:8b, falling back to heuristics."""
    endpoint = f"{settings.ollama_url.rstrip('/')}/api/chat"
    hints = ", ".join(sorted({name for name in contact_names if name})[:60])
    
    # Build user content with conversation history for multi-turn context
    if conversation_history:
        history_lines = []
        for msg in conversation_history[-8:]:  # Last 8 messages max
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role in ("user", "assistant") and content:
                history_lines.append(f"{role.capitalize()}: {content}")
        history_text = "\n".join(history_lines)
        user_content = f"Known contacts (reference only): {hints}\n\nConversation history:\n{history_text}\n\nCurrent request:\n{user_message}"
    else:
        user_content = f"Known contacts (reference only): {hints}\n\nUser request:\n{user_message}"

    parsed: dict[str, Any] | None = None
    try:
        response = httpx.post(
            endpoint,
            json={
                "model": settings.ollama_fallback_model,  # qwen3:8b
                "messages": [
                    {"role": "system", "content": _CHAT_INTENT_SYSTEM},
                    {"role": "user", "content": user_content},
                ],
                "stream": False,
                "format": _CHAT_INTENT_SCHEMA,
                "think": False,
                "options": {
                    "temperature": 0.2,
                    "top_p": 0.9,
                    "top_k": 20,
                    "num_ctx": settings.ollama_num_ctx,
                },
            },
            timeout=120,
        )
        if response.status_code == 200:
            content = response.json().get("message", {}).get("content", "")
            content = re.sub(r" thinking.*?\*/", "", content, flags=re.DOTALL).strip()
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content).strip()
            parsed = _normalize_intent(json.loads(content))
    except Exception:
        parsed = None

    if parsed is None:
        parsed = _heuristic_intent(user_message, gazetteer)
        parsed["source"] = "heuristic"
    else:
        parsed["source"] = "ollama"
    return parsed

def _default_draft_profile() -> UserStyleProfile:
    """Temporary voice for review-only chat drafts before calibration."""
    return UserStyleProfile(
        profile_id=DEFAULT_DRAFT_PROFILE_ID,
        created_at=datetime.now(timezone.utc),
        deterministic_stylometry=StylometryMetrics(),
        global_style_card=GlobalStyleCard(
            formality="semi-formal", tone="clear and professional", directness="balanced",
            vocabulary_level="standard-professional", sentence_structure="warm & conversational",
            formatting_preferences=[], characteristic_phrases=[], source="heuristic",
            sampled_email_count=0,
        ),
        corpus_statistics=CorpusStatistics(total_sent_emails=0, clean_emails_retained=0),
    )


def _fallback_draft(profile: UserStyleProfile, primary_name: str, intent_bullets: str) -> str:
    """Deterministic, clearly-labelled skeleton used only when the model is offline."""
    stylometry = profile.deterministic_stylometry
    first_name = (primary_name or "").split()[0] if primary_name else ""
    greeting = ""
    if stylometry.top_greetings:
        greeting = stylometry.top_greetings[0].pattern.replace("{first_name}", first_name).strip()
    if not greeting:
        greeting = f"Hi {first_name}," if first_name else "Hi,"
    signoff = stylometry.exact_signoff or "Best"
    body = intent_bullets or "(no points provided)"
    return f"{greeting}\n\n{body}\n\n{signoff}"


def _first_name_from_email(email: str | None) -> str:
    """Derive a friendly first name from a recipient address local-part."""
    if not email or "@" not in email:
        return ""
    local = email.split("@", 1)[0]
    for separator in (".", "_", "-", "+"):
        local = local.split(separator, 1)[0]
    return local.capitalize()


def _resolve_primary_name(resolution_list: list[Any]) -> str:
    for resolution in resolution_list:
        matched = getattr(resolution, "matched", None)
        if matched is not None:
            return matched.full_name or matched.email
    return ""


def build_email_session_title(to_recipients: list[str], subject: str, fallback_message: str = "") -> str:
    """Generate a crisp session title from email recipients and subject.
    
    Returns a title like 'Jatin — AR&VR Project Proposal' (max ~52 chars).
    Uses resolved first name from recipient email/local-part + clean subject.
    Falls back to keywords from user message when subject is not provided.
    """
    # Get recipient display name
    recipient_name = ""
    if to_recipients:
        first_to = to_recipients[0]
        # Try to extract a readable name from the email
        if "@" in first_to:
            local = first_to.split("@")[0]
            # Clean up local part: jatin.mehta -> Jatin
            for sep in (".", "_", "-", "+"):
                local = local.split(sep)[0]
            if local.isalpha() and 2 <= len(local) <= 20:
                recipient_name = local.capitalize()
            else:
                recipient_name = first_to
        else:
            recipient_name = first_to
    
    # Clean subject: remove Re:, Fwd:, etc.
    clean_subject = subject.strip()
    for prefix in ("Re:", "RE:", "Fwd:", "FWD:", "Fw:", "FW:"):
        if clean_subject.startswith(prefix):
            clean_subject = clean_subject[len(prefix):].strip()
    
    # Build title
    if recipient_name and clean_subject:
        title = f"{recipient_name} — {clean_subject}"
    elif recipient_name and not clean_subject:
        # Extract keywords from fallback message when subject is empty
        # Filter out common words
        stopwords = {"send", "email", "to", "about", "the", "a", "an", "and", "or", "for", "with", "me", "my", "please", "write", "draft"}
        words = [w.strip(".,!?") for w in fallback_message.lower().split() if w.strip(".,!?") not in stopwords and len(w.strip(".,!?")) > 2]
        keywords = " ".join(words[:5]) if words else ""
        if keywords:
            title = f"{recipient_name} — {keywords}"
        else:
            title = f"Email to {recipient_name}"
    elif clean_subject:
        title = clean_subject
    else:
        # Fallback to first few words of user message
        words = fallback_message.strip().split()[:8]
        title = " ".join(words) if words else "New session"
    
    # Truncate to ~52 chars
    if len(title) > 52:
        title = title[:49].rstrip() + "..."
    
    return title or "New session"


def _extract_email_from_clarification(text: str) -> tuple[str | None, str | None]:
    """Extract name->email mapping from a clarification response.
    
    Returns (name, email) if found, else (None, None).
    Handles patterns like:
    - "jatin's email is jatin@example.com"
    - "the email of jatin is jatin@example.com"
    - "jatin: jatin@example.com"
    - "jatin@example.com" (bare email)
    """
    import re
    text_lower = text.strip().lower()
    
    # Pattern 1: "name's email is email@domain" or "email of name is email@domain"
    patterns = [
        r"(\w+(?:\s+\w+)?)\s*(?:email|address)\s*(?:is|=)\s*([^\s]+@[^\s]+\.[^\s]+)",
        r"email\s+(?:of|for)\s+(\w+(?:\s+\w+)?)\s*(?:is|=)\s*([^\s]+@[^\s]+\.[^\s]+)",
        r"(\w+(?:\s+\w+)?)\s*[:=]\s*([^\s]+@[^\s]+\.[^\s]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text_lower)
        if match:
            name = match.group(1).strip()
            email = match.group(2).strip().lower()
            return name, email
    
    # Pattern 2: Bare email address (if it's the only thing or looks like a direct answer)
    email_match = re.search(r"([^\s]+@[^\s]+\.[^\s]+)", text)
    if email_match:
        email = email_match.group(1).strip().lower()
        # Try to infer name from local part
        local = email.split("@")[0]
        name = local.replace(".", " ").replace("_", " ").replace("-", " ").title()
        return name, email
    
    return None, None


def _gpu_status() -> dict[str, Any]:
    """Return concise NVIDIA telemetry when nvidia-smi is available."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            check=True,
            text=True,
            timeout=5,
        )
        name, total, free = [part.strip() for part in result.stdout.strip().splitlines()[0].split(",")]
        return {"available": True, "name": name, "vram_total_mib": int(total), "vram_free_mib": int(free)}
    except (FileNotFoundError, subprocess.SubprocessError, ValueError, IndexError):
        return {"available": False}


def _sentence_transformer_cache_status(settings: Settings) -> dict[str, Any]:
    """Check cache presence only: health checks must never trigger a model download."""
    embedder = LocalEmbedder(cache_dir=settings.hf_home)
    return {
        "model": settings.sentence_transformer_model,
        "cache_ready": embedder.is_model_cached(),
        "cache_dir": str(embedder.model_dir if embedder.model_dir.is_dir() else settings.hf_home),
    }


def _connector_from_request(request: OnboardingRequest, settings: Settings):
    """Construct a connector without persisting password-like request fields."""
    credentials = request.credentials
    if request.provider == "gmail":
        client_path = credentials.get("client_secrets_file") or str(settings.google_client_secrets_file)
        if not client_path:
            raise ConnectorError("gmail credentials.client_secrets_file is required.")
        return GmailConnector(
            Path(client_path).expanduser(),
            settings.oauth_token_dir / "gmail_token.json",
        )
    if request.provider == "outlook":
        return OutlookGraphConnector(
            access_token=credentials.get("access_token"),
            acc_settings=settings,
            client_id=str(credentials.get("client_id", "")),
            tenant_id=str(credentials.get("tenant_id", "common")),
        )
    if request.provider == "zoho":
        return ZohoMailConnector(
            email_address=str(credentials.get("email", "")),
            app_password=str(credentials.get("app_password", "")),
            region=str(credentials.get("region", "in")),
        )
    if request.provider == "imap":
        return ImapConnector(
            host=str(credentials.get("host", "")),
            username=str(credentials.get("username", "")),
            password=str(credentials.get("password", "")),
            folder=str(credentials.get("folder", "Sent")),
            port=int(credentials.get("port", 993)),
        )
    path = request.file_path or credentials.get("file_path")
    if not path:
        raise ConnectorError("mbox requires file_path or credentials.file_path.")
    return LocalMailFileConnector(Path(path).expanduser(), outbox_dir=settings.local_user_data_dir)


def _clean_and_persist(raw_records: list[RawSentEmail], store: ProfileStore, settings: Settings) -> OnboardingStatus:
    """Persist raw extraction and its clean retained subset as a single pipeline stage."""
    store.save_raw_emails(raw_records)
    cleaned = [
        record
        for raw in raw_records
        if (record := clean_raw_email(raw, minimum_words=settings.minimum_clean_words)) is not None
    ]
    storage_path = store.save_cleaned_emails(cleaned)
    return OnboardingStatus(
        provider="local",
        extracted_emails=len(raw_records),
        clean_emails_retained=len(cleaned),
        dropped_emails=len(raw_records) - len(cleaned),
        storage_path=str(storage_path),
    )


def _run_post_connect_pipeline(
    settings: Settings, client_secrets_file: Path, token_file: Path, limit: int
) -> None:
    """Extraction -> cleaning -> profiling -> indexing -> contacts, all best-effort.

    Runs as a background task after the OAuth callback so the redirect is immediate.
    """
    try:
        connector = GmailConnector(client_secrets_file, token_file)
        records = connector.fetch_sent_emails(limit)
        store = ProfileStore(settings)
        _clean_and_persist(records, store, settings)
        cleaned = store.load_cleaned_emails()
        if not cleaned:
            return

        metrics = compute_stylometry(cleaned)
        try:
            card = QwenStyleProfiler(settings).profile(cleaned, metrics)
            profile = UserStyleProfile(
                profile_id=str(uuid.uuid4()),
                created_at=datetime.now(timezone.utc),
                deterministic_stylometry=metrics,
                global_style_card=card,
                corpus_statistics=store.corpus_statistics(cleaned),
            )
            store.save_profile(profile)
        except ProfilerUnavailable:
            pass

        try:
            embedder = LocalEmbedder()
            embedder.load()
            LanceDBVectorStore(settings).index_emails(cleaned, embedder, force_recreate=True)
        except Exception:
            pass

        try:
            ContactResolver(settings.contacts_path).rebuild_from_emails(cleaned)
        except Exception:
            pass
    except Exception:
        # Never let a background extraction failure surface to the user's browser.
        pass


def _resolve_rule_id(
    store: ProfileStore, rule_id: str, scope: str | None
) -> tuple[str, str | None, int]:
    """Resolve a learned-rule id into ``(scope, recipient_email, index)``.

    Supported identifiers are the deterministic ``global:<index>`` and
    ``recipient:<email>:<index>`` forms. As a convenience the exact text of a
    global rule is also accepted.
    """
    raw = unquote(rule_id or "").strip()
    if scope == "recipient" and not raw.startswith("recipient:"):
        return "recipient", raw.lower(), 0
    if raw.startswith("global:"):
        try:
            return "global", None, int(raw.split(":", 1)[1])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Malformed global rule id.") from exc
    if raw.startswith("recipient:"):
        remainder = raw[len("recipient:"):]
        email, separator, index = remainder.rpartition(":")
        if not separator:
            raise HTTPException(status_code=400, detail="Malformed recipient rule id.")
        try:
            return "recipient", email.lower(), int(index)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Malformed recipient rule id.") from exc
    profile = store.load_profile()
    if profile is not None:
        for index, text in enumerate(profile.global_learned_rules):
            if text == raw:
                return "global", None, index
    raise HTTPException(status_code=404, detail="Learned rule not found for this account.")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create an application instance suitable for production or isolated tests."""
    runtime_settings = settings or Settings()
    account_manager = AccountManager(runtime_settings.local_user_data_dir)

    try:
        embedder = LocalEmbedder()
    except Exception:
        embedder = None  # type: ignore[assignment]

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        runtime_settings.ensure_local_directories()
        # Load the embedding model on first use, after the UI is available.
        yield

    app = FastAPI(title="Personalized AI Email Writer Local Backend", version=VERSION, lifespan=lifespan)
    app.state.settings = runtime_settings
    app.state.account_manager = account_manager
    app.state.oauth_flows = {}
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:1420",
            "http://127.0.0.1:1420",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:5174",
            "http://127.0.0.1:5174",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # --- Account resolution (X-Account-ID enforcement) ----------------------
    def _resolve_account(x_account_id: str | None) -> tuple[AccountInfo | None, Settings]:
        """Resolve the account selected by the header to its isolated Settings."""
        if x_account_id:
            account = account_manager.get_account(x_account_id)
            if account is None:
                raise HTTPException(status_code=404, detail=f"Unknown account '{x_account_id}'.")
            return account, runtime_settings.for_account(account.account_id)
        active = account_manager.get_active_account()
        if active is not None:
            return active, runtime_settings.for_account(active.account_id)
        return None, runtime_settings

    def account_header(
        values: Annotated[list[str] | None, Header(alias="X-Account-ID")] = None,
    ) -> str | None:
        if values is None:
            return None
        if len(values) != 1 or not values[0].strip():
            raise HTTPException(status_code=400, detail="Provide exactly one nonempty X-Account-ID.")
        return values[0]

    def account_ctx(
        x_account_id: str | None = Depends(account_header),
    ) -> tuple[AccountInfo | None, Settings]:
        """FastAPI dependency enforcing account isolation across /api/* endpoints.

        ``X-Account-ID`` is authoritative: an unknown id yields 404. When the header is
        omitted the active account is used, so single-account and CLI callers keep working.
        """
        return _resolve_account(x_account_id)

    def _resolution_account_id(account: AccountInfo | None, acc_settings: Settings) -> str:
        """Stable account id for resolution metadata (header/body already verified)."""
        if account is not None and account.account_id:
            return account.account_id
        name = acc_settings.local_user_data_dir.name
        return name if name and name not in (".", "/") else "unknown"

    def _build_resolution_context(
        acc_settings: Settings,
        account_id: str,
        to_recipients: list[str],
        cc_recipients: list[str],
        bcc_recipients: list[str],
        store: ProfileStore,
        query_text: str = "",
        current_instructions: str = "",
        k: int = 5,
    ) -> dict[str, Any]:
        """Run the deterministic policy layer before any model call."""
        recipient_profiles: dict[str, dict[str, Any]] = {}
        for email in to_recipients + cc_recipients:
            if not email:
                continue
            recipient_profile = store.get_recipient_profile(email)
            if recipient_profile:
                recipient_profiles[email.lower()] = recipient_profile.model_dump(mode="json")
        style_profile = store.load_profile()
        global_profile = style_profile.model_dump(mode="json") if style_profile is not None else None

        retrieved: list[dict[str, Any]] = []
        if embedder is not None and to_recipients:
            try:
                embedder.load()
                primary = to_recipients[0]
                domain = primary.split("@")[-1] if "@" in primary else None
                retrieved = LanceDBVectorStore(acc_settings).retrieve_few_shot_examples(
                    embedder=embedder,
                    recipient_email=primary,
                    recipient_domain=domain,
                    query_text=query_text,
                    k=k,
                    target_audience_mode=classify_audience(to_recipients, cc_recipients, bcc_recipients),
                    strict_audience=True,
                )
            except Exception:
                retrieved = []

        return resolve_draft_context(
            to=to_recipients,
            cc=cc_recipients,
            bcc=bcc_recipients,
            account_id=account_id,
            retrieved_emails=retrieved,
            recipient_profiles=recipient_profiles,
            global_profile=global_profile,
            current_instructions=current_instructions,
        )

    def _connector_for_account(acc_settings: Settings):
        """Resolve the outbound/send connector for the account via the central factory."""
        return get_connector_for_account(
            acc_settings.local_user_data_dir.name,
            runtime_settings,
            account_manager,
            purpose="send",
        )

    def _inbox_connector_for_account(acc_settings: Settings):
        """Resolve the read-only inbox connector for the account via the central factory."""
        return get_connector_for_account(
            acc_settings.local_user_data_dir.name,
            runtime_settings,
            account_manager,
            purpose="inbox",
        )

    def _revise_staged_draft(
        acc_settings: Settings,
        request: DraftTweakRequest,
        account_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Re-resolve the audience, revise with the resolved policy, and persist it."""
        store = ProfileStore(acc_settings)
        pending = store.load_pending_draft(request.draft_id)
        if pending is None:
            raise HTTPException(status_code=404, detail="Pending draft not found.")
        profile = store.load_profile()
        if profile is None and pending["profile_id"] == DEFAULT_DRAFT_PROFILE_ID:
            profile = _default_draft_profile()
        if profile is None:
            raise HTTPException(status_code=409, detail="The sender style profile is unavailable.")

        request_data = dict(pending["request"])
        to_recipients = request.current_to if request.current_to is not None else request_data.get("to", [])
        cc_recipients = request.current_cc if request.current_cc is not None else request_data.get("cc", [])
        bcc_recipients = request.current_bcc if request.current_bcc is not None else request_data.get("bcc", [])
        subject = request.current_subject if request.current_subject is not None else request_data.get("subject", "")
        body = request.current_body if request.current_body is not None else pending.get("draft", "")
        if not to_recipients:
            raise HTTPException(status_code=422, detail="A staged draft must retain at least one To recipient.")

        # Recompute audience on EVERY tweak: adding a Cc flips to group_cc and
        # removing it restores the recipient's 1:1 rules; Bcc broadcasts.
        context = _build_resolution_context(
            acc_settings,
            account_id,
            to_recipients,
            cc_recipients,
            bcc_recipients,
            store,
            query_text=f"{subject} {body} {request.tweak_instruction}".strip(),
            current_instructions=request.tweak_instruction,
        )
        audience_type = str(context["audience_type"])
        resolution_meta = dict(context["resolution_meta"])

        try:
            revised = QwenDrafter(acc_settings).revise_email_draft(
                profile=profile,
                subject=subject,
                body=body,
                tweak_instruction=request.tweak_instruction,
                to_recipients=to_recipients,
                cc_recipients=cc_recipients,
                bcc_recipients=bcc_recipients,
                context=context,
            )
        except DrafterUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        if not revised["body"].strip():
            raise HTTPException(status_code=503, detail="The model returned an empty revision. Your draft is unchanged.")

        request_data.update({
            "to": to_recipients,
            "cc": cc_recipients,
            "bcc": bcc_recipients,
            "subject": revised["subject"],
            "audience_type": audience_type,
            "resolution_meta": resolution_meta,
        })
        if not store.update_pending_draft(
            request.draft_id, request_data, revised["body"],
            audience_type=audience_type, resolution_meta=resolution_meta,
        ):
            raise HTTPException(status_code=404, detail="Pending draft disappeared during revision.")
        store.record_pilot_event("draft_refined", audience_type=audience_type, draft_id=request.draft_id)

        session_store = ChatSessionStore(acc_settings.chat_sessions_path)
        card = session_store.update_draft_card_by_draft_id(
            request.draft_id,
            subject=revised["subject"],
            body=revised["body"],
            status="PENDING_REVIEW",
            to=to_recipients,
            cc=cc_recipients,
            bcc=bcc_recipients,
            audience_type=audience_type,
            resolution_meta=resolution_meta,
        )
        return {
            "draft_id": request.draft_id,
            **revised,
            "audience_type": audience_type,
            "resolution_meta": resolution_meta,
        }, card

    def _looks_like_draft_tweak(text: str) -> bool:
        lowered = text.strip().lower()
        if "@" in lowered or re.search(r"\b(?:send|email|write)\s+(?:an?\s+)?email\s+to\b", lowered):
            return False
        return bool(re.search(
            r"\b(?:tweak|revise|rewrite|make\s+(?:it|this|the draft)|let\s+(?:it|this|the draft)\s+be|"
            r"(?:so|too|very|less|bit)\s+(?:formal|casual|stiff|wordy|robotic|corporate|informal)|"
            r"more\s+(?:casual|formal|concise|brief|direct|friendly|warm|polite|professional|human|natural|conversational)|"
            r"less\s+(?:formal|wordy|stiff|robotic|corporate))\b",
            lowered,
        ))

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        """Report local inference, GPU, and embedding-cache readiness without downloading models."""
        retrieval_info: dict[str, Any] = {
            "embedder_loaded": bool(embedder and embedder.is_loaded),
            "embedder_cached": bool(embedder and embedder.is_model_cached()),
        }
        try:
            retrieval_info["vector_store_count"] = LanceDBVectorStore(runtime_settings).count()
        except Exception:
            retrieval_info["vector_store_count"] = 0

        qwen_avail = QwenStyleProfiler(runtime_settings).availability()
        gen_avail = QwenDrafter(runtime_settings).availability()
        gpu_info = _gpu_status()

        accounts = account_manager.list_accounts()
        active = account_manager.get_active_account()
        return {
            "status": "ok",
            "version": app.version,
            "qwen": {
                **qwen_avail,
                "available": qwen_avail.get("preferred_ollama_model_available", False),
                "model_available": qwen_avail.get("preferred_ollama_model_available", False),
            },
            "generation": {
                **gen_avail,
                "available": gen_avail.get("preferred_ollama_model_available", False),
                "model_available": gen_avail.get("preferred_ollama_model_available", False),
            },
            "gpu": {
                **gpu_info,
                "gpu_name": gpu_info.get("name"),
            },
            "sentence_transformer": _sentence_transformer_cache_status(runtime_settings),
            "local_user_data_dir": str(runtime_settings.local_user_data_dir),
            "retrieval": retrieval_info,
            "automation": {
                "dispatcher_ready": True,
                "style_learner_ready": True,
            },
            "accounts": {
                "count": len(accounts),
                "active_account_id": active.account_id if active else None,
            },
        }

    # --- Google identity login ------------------------------------------------
    def _oauth_client_file() -> Path | None:
        """Return the configured OAuth client file, including the local upload path."""
        uploaded = runtime_settings.local_user_data_dir / "client_secret.json"
        if uploaded.is_file():
            return uploaded
        if runtime_settings.google_client_secrets_file.is_file():
            return runtime_settings.google_client_secrets_file
        if runtime_settings.google_client_id:
            # Installed-app OAuth clients are public clients. A client ID is
            # enough to start the PKCE account chooser flow; no mailbox scope is
            # requested here.
            generated = runtime_settings.local_user_data_dir / "google_identity_client.json"
            generated.write_text(
                json.dumps(
                    {
                        "installed": {
                            "client_id": runtime_settings.google_client_id,
                            "project_id": "proteus-local",
                            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                            "token_uri": "https://oauth2.googleapis.com/token",
                            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                            "redirect_uris": [runtime_settings.google_oauth_redirect_uri],
                        }
                    }
                ),
                encoding="utf-8",
            )
            return generated
        return None

    def _create_or_update_identity(
        email: str,
        display_name: str,
        avatar_url: str = "",
        provider: str = "gmail",
    ) -> AccountInfo:
        existing = account_manager.get_account_by_email(email)
        if existing is not None:
            account = account_manager.update_account(
                existing.account_id,
                display_name=display_name,
                avatar_url=avatar_url,
                provider=existing.provider if existing.mailbox_connected else provider,
            ) or existing
        else:
            account = account_manager.create_account(
                email=email,
                display_name=display_name,
                provider=provider,
                avatar_url=avatar_url,
                mailbox_connected=False,
            )
        account_manager.set_active_account(account.account_id)
        return account

    flow_lock = Lock()

    def _remember_flow(state, provider, account_id, redirect_uri, **details):
        if account_id is not None and not account_manager.get_account(account_id):
            raise HTTPException(status_code=404, detail="Mailbox account no longer exists.")
        now = time.time()
        with flow_lock:
            flows = app.state.oauth_flows
            for key in list(flows):
                if flows[key]["created_at"] <= now - 900:
                    del flows[key]
            flows[state] = dict(provider=provider, account_id=account_id, redirect_uri=redirect_uri,
                                created_at=now, **details)

    def _consume_flow(state, provider):
        with flow_lock:
            pending = app.state.oauth_flows.pop(state, None)
        if (pending and pending["provider"] == provider
                and 0 <= time.time() - pending["created_at"] < 900):
            return pending
        return None

    def _finish_mailbox(pending, email, display_name, provider, save, background_tasks):
        workspace = runtime_settings.frontend_url.rstrip("/") + "/workspace"
        account = account_manager.get_account_by_email(email)
        target = pending["account_id"]
        if target is not None and (not account or account.account_id != target):
            return RedirectResponse(f"{workspace}?auth=error&reason=account_mismatch")
        if account is None:
            account = account_manager.create_account(email=email, display_name=display_name, provider=provider)
        settings = runtime_settings.for_account(account.account_id)
        try:
            save(settings)
        except Exception:
            return RedirectResponse(f"{workspace}?auth=error&reason=credential_storage_failed")
        updated = account_manager.update_account(account.account_id, display_name=display_name,
                                                 provider=provider, mailbox_connected=True)
        if not updated:
            return RedirectResponse(f"{workspace}?auth=error&reason=account_mismatch")
        account_manager.set_active_account(account.account_id)
        if not ProfileStore(settings).get_initial_sync_state()["initial_sync_completed"]:
            background_tasks.add_task(start_initial_sync, account.account_id, runtime_settings, account_manager)
        return RedirectResponse(f"{workspace}?auth=success&account_id={account.account_id}")

    @app.post("/api/auth/google/start", response_model=GoogleAuthStartResponse)
    def google_auth_start(account_id: str | None = None) -> GoogleAuthStartResponse:
        """Begin the Google OAuth2 desktop flow and return the consent URL."""
        client_file = _oauth_client_file()
        if client_file is None:
            raise HTTPException(status_code=400, detail="MISSING_OAUTH_CONFIG")
        connector = GmailConnector(
            client_file,
            runtime_settings.oauth_token_dir / "pending_identity.json",
            scopes=list(runtime_settings.google_oauth_scopes) + (
                [GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE] if account_id is not None else []
            ),
        )
        redirect_uri = runtime_settings.google_oauth_redirect_uri
        state = secrets.token_urlsafe(24)
        try:
            flow, auth_url, returned_state = connector.authorization_url(
                redirect_uri=redirect_uri, state=state
            )
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Persist the flow (with its PKCE verifier) until the callback arrives.
        _remember_flow(returned_state, "google", account_id, redirect_uri, flow=flow, connector=connector)
        return GoogleAuthStartResponse(auth_url=auth_url, state=returned_state, redirect_uri=redirect_uri)

    @app.get("/api/auth/google/callback")
    def google_auth_callback(
        background_tasks: BackgroundTasks,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> RedirectResponse:
        """Exchange the code, create/activate the account, then redirect to the frontend."""
        frontend = runtime_settings.frontend_url.rstrip("/")
        pending = _consume_flow(state, "google")
        if not pending:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=unknown_or_expired_state")
        if error or not code:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=authorization_denied")
        connector = pending["connector"]
        try:
            credentials = connector.exchange_code(pending["flow"], code, pending.get("redirect_uri"))
        except ConnectorError:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=exchange_failed")

        try:
            info = connector.fetch_user_info(credentials)
        except ConnectorError:
            info = {}

        email = str(info.get("email") or "").strip().lower()
        if not email:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=no_email_returned")

        display_name = str(info.get("name") or email.split("@")[0])
        avatar_url = str(info.get("picture") or "")

        if pending["account_id"] is not None:
            granted = credentials.granted_scopes
            if granted is None:
                granted = credentials.scopes
            if not {GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE}.issubset(granted or []):
                return RedirectResponse(f"{frontend}/workspace?auth=error&reason=missing_mailbox_scopes")
            if not credentials.refresh_token:
                return RedirectResponse(f"{frontend}/workspace?auth=error&reason=missing_refresh_token")
            return _finish_mailbox(
                pending, email, display_name, "gmail",
                lambda settings: connector.save_credentials(credentials, settings.oauth_token_dir / "gmail_token.json"),
                background_tasks,
            )

        account = _create_or_update_identity(email, display_name, avatar_url)
        return RedirectResponse(url=f"{frontend}/workspace?auth=success&account_id={account.account_id}")

    @app.get("/api/auth/google/status", response_model=GoogleOAuthCredentialsStatus)
    def google_auth_status() -> GoogleOAuthCredentialsStatus:
        """Check whether a Google identity OAuth client is configured."""
        if _oauth_client_file() is not None:
            return GoogleOAuthCredentialsStatus(configured=True, message="Google identity OAuth is configured")
        return GoogleOAuthCredentialsStatus(
            configured=False,
            message="Google OAuth credentials are not configured. Use the local identity setup or upload client_secret.json.",
        )

    @app.post("/api/auth/google/upload-credentials", response_model=GoogleOAuthCredentialsStatus)
    def google_auth_upload_credentials(request: GoogleOAuthCredentialsUpload) -> GoogleOAuthCredentialsStatus:
        """Upload and validate Google OAuth client_secret.json."""
        import json
        try:
            creds = json.loads(request.client_secret_json)
            if not isinstance(creds, dict) or ("web" in creds) == ("installed" in creds):
                raise ValueError("Expected one web or installed Google OAuth client.")
            config = creds.get("web") or creds.get("installed")
            if not isinstance(config, dict) or not all(
                isinstance(config.get(k), str) and config[k].strip() for k in ("client_id", "client_secret")
            ):
                raise ValueError("Upload the Google OAuth client JSON with a client ID and secret.")
            if (config.get("auth_uri") not in ("https://accounts.google.com/o/oauth2/auth",
                                               "https://accounts.google.com/o/oauth2/v2/auth")
                    or config.get("token_uri") != "https://oauth2.googleapis.com/token"):
                raise ValueError("Expected Google OAuth authorization and token endpoints.")
            redirects = config.get("redirect_uris")
            if "web" in creds and (not isinstance(redirects, list)
                                   or runtime_settings.google_oauth_redirect_uri not in redirects):
                raise ValueError(f"Register this redirect URI in Google Cloud: {runtime_settings.google_oauth_redirect_uri}")
            client_secrets_path = runtime_settings.local_user_data_dir / "client_secret.json"
            client_secrets_path.write_text(
                protect_secret(request.client_secret_json, runtime_settings.local_user_data_dir), encoding="utf-8"
            )
            return GoogleOAuthCredentialsStatus(configured=True, message="Google OAuth credentials uploaded successfully")
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid JSON format")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail="Failed to save Google client configuration.")

    @app.post("/api/auth/identity")
    def local_identity_login(request: IdentityLoginRequest) -> dict[str, Any]:
        """Create a local signed-in identity when OAuth is not configured."""
        email = request.email.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise HTTPException(status_code=422, detail="Enter a valid email address.")
        account = _create_or_update_identity(email, request.display_name.strip(), provider=request.provider)
        return {"account": account.to_dict()}

    @app.post("/api/onboarding/connect-app-password", response_model=MailboxConnectResponse)
    def connect_app_password(
        request: ConnectAppPasswordRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> MailboxConnectResponse:
        """Verify Gmail IMAP + SMTP, ingest Sent mail, then unlock the account."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID is required to unlock a mailbox.")
        app_password = "".join(request.app_password.split())
        if len(app_password) != 16:
            raise HTTPException(status_code=400, detail="Google App Passwords must contain exactly 16 characters.")

        connector = GmailAppPasswordConnector(account.email, app_password)
        try:
            connector.verify_connection()
            raw_records = connector.fetch_sent_emails(request.limit)
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # A saved profile can restore the connection flag. Persist credentials first.
        secret_path = acc_settings.local_user_data_dir / "app_password.bin"
        try:
            secret_path.write_text(protect_secret(app_password, acc_settings.local_user_data_dir), encoding="utf-8")
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=500, detail="Could not save Gmail mailbox credentials.") from exc

        store = ProfileStore(acc_settings)
        status = _clean_and_persist(raw_records, store, acc_settings)
        cleaned = store.load_cleaned_emails()
        if cleaned:
            try:
                metrics = compute_stylometry(cleaned)
                profile = UserStyleProfile(
                    profile_id=str(uuid.uuid4()),
                    created_at=datetime.now(timezone.utc),
                    deterministic_stylometry=metrics,
                    global_style_card=QwenStyleProfiler(acc_settings).profile(cleaned, metrics),
                    corpus_statistics=store.corpus_statistics(cleaned),
                )
                store.save_profile(profile)
            except Exception:
                pass
            try:
                account_embedder = LocalEmbedder()
                account_embedder.load()
                LanceDBVectorStore(acc_settings).index_emails(cleaned, account_embedder, force_recreate=True)
            except Exception:
                pass
            try:
                ContactResolver(acc_settings.contacts_path).rebuild_from_emails(cleaned)
            except Exception:
                pass

        updated = account_manager.update_account(account.account_id, mailbox_connected=True) or account
        if not store.get_initial_sync_state()["initial_sync_completed"]:
            start_initial_sync(updated.account_id, runtime_settings, account_manager)
        return MailboxConnectResponse(
            account=updated.to_dict(),
            extracted_emails=status.extracted_emails,
            clean_emails_retained=status.clean_emails_retained,
            message="Mailbox verified and Sent mail ingestion completed.",
        )

    def _ingest_sent_records(acc_settings: Settings, raw_records: list[RawSentEmail]) -> OnboardingStatus:
        store = ProfileStore(acc_settings)
        status = _clean_and_persist(raw_records, store, acc_settings)
        cleaned = store.load_cleaned_emails()
        if cleaned:
            try:
                metrics = compute_stylometry(cleaned)
                profile = UserStyleProfile(
                    profile_id=str(uuid.uuid4()),
                    created_at=datetime.now(timezone.utc),
                    deterministic_stylometry=metrics,
                    global_style_card=QwenStyleProfiler(acc_settings).profile(cleaned, metrics),
                    corpus_statistics=store.corpus_statistics(cleaned),
                )
                store.save_profile(profile)
            except Exception:
                pass
            try:
                account_embedder = LocalEmbedder()
                account_embedder.load()
                LanceDBVectorStore(acc_settings).index_emails(cleaned, account_embedder, force_recreate=True)
            except Exception:
                pass
            try:
                ContactResolver(acc_settings.contacts_path).rebuild_from_emails(cleaned)
            except Exception:
                pass
        return status

    def _run_connector_ingestion_bg(account_id: str, limit: int = 200) -> None:
        try:
            connector = get_connector_for_account(account_id, runtime_settings, account_manager, purpose="sent")
            raw_records = connector.fetch_sent_emails(limit)
            _ingest_sent_records(runtime_settings.for_account(account_id), raw_records)
        except Exception:
            pass

    # --- Outlook / Microsoft 365 Graph OAuth2 -------------------------------
    @app.get("/api/auth/outlook/status", response_model=OutlookOAuthStatusResponse)
    def outlook_auth_status() -> OutlookOAuthStatusResponse:
        cfg = load_outlook_oauth_config(runtime_settings)
        redirect_uri = runtime_settings.outlook_oauth_redirect_uri
        if cfg:
            return OutlookOAuthStatusResponse(
                configured=True,
                tenant_id=cfg.get("tenant_id", "common"),
                has_client_secret=bool(cfg.get("client_secret")),
                redirect_uri=redirect_uri,
                message="Microsoft Outlook OAuth2 is configured.",
            )
        return OutlookOAuthStatusResponse(
            configured=False,
            tenant_id="common",
            has_client_secret=False,
            redirect_uri=redirect_uri,
            message="Outlook Application (client) ID is not configured yet.",
        )

    @app.post("/api/auth/outlook/configure", response_model=OutlookOAuthStatusResponse)
    def outlook_auth_configure(request: OutlookOAuthConfigureRequest) -> OutlookOAuthStatusResponse:
        try:
            cfg = save_outlook_oauth_config(
                runtime_settings,
                client_id=request.client_id,
                client_secret=request.client_secret,
                tenant_id=request.tenant_id,
            )
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return OutlookOAuthStatusResponse(
            configured=True,
            tenant_id=cfg["tenant_id"],
            has_client_secret=bool(cfg.get("client_secret")),
            redirect_uri=runtime_settings.outlook_oauth_redirect_uri,
            message="Outlook OAuth2 configuration saved.",
        )

    @app.post("/api/auth/outlook/start", response_model=OutlookAuthStartResponse)
    def outlook_auth_start(account_id: str | None = None) -> OutlookAuthStartResponse:
        cfg = load_outlook_oauth_config(runtime_settings)
        if cfg is None:
            raise HTTPException(status_code=400, detail="MISSING_OUTLOOK_OAUTH_CONFIG")
        state = secrets.token_urlsafe(24)
        code_verifier, code_challenge = generate_pkce_pair()
        redirect_uri = runtime_settings.outlook_oauth_redirect_uri
        auth_url = build_outlook_auth_url(cfg, redirect_uri=redirect_uri, state=state, code_challenge=code_challenge)
        _remember_flow(state, "outlook", account_id, redirect_uri, code_verifier=code_verifier)
        return OutlookAuthStartResponse(auth_url=auth_url, state=state, redirect_uri=redirect_uri)

    @app.get("/api/auth/outlook/callback")
    def outlook_auth_callback(
        background_tasks: BackgroundTasks,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> RedirectResponse:
        frontend = runtime_settings.frontend_url.rstrip("/")
        pending = _consume_flow(state, "outlook")
        if not pending:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=unknown_or_expired_state")
        if error or not code:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=authorization_denied")
        cfg = load_outlook_oauth_config(runtime_settings)
        if cfg is None:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=outlook_config_missing")
        try:
            tokens = exchange_outlook_code(
                cfg,
                code=code,
                redirect_uri=str(pending.get("redirect_uri") or runtime_settings.outlook_oauth_redirect_uri),
                code_verifier=str(pending.get("code_verifier", "")),
            )
            me = fetch_microsoft_user_info(str(tokens["access_token"]))
        except ConnectorError:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=outlook_exchange_failed")

        email = str(me.get("mail") or me.get("userPrincipalName") or "").strip().lower()
        if not email:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=no_email_returned")
        display_name = str(me.get("displayName") or email.split("@")[0])

        return _finish_mailbox(pending, email, display_name, "outlook",
                               lambda settings: save_outlook_tokens(settings, tokens), background_tasks)

    @app.post("/api/onboarding/connect-zoho", response_model=MailboxConnectResponse)
    def connect_zoho(
        request: ConnectZohoRequest,
        x_account_id: str | None = Depends(account_header),
    ) -> MailboxConnectResponse:
        """Validate Zoho IMAP+SMTP (with pro->free fallback), encrypt credentials, and ingest Sent mail."""
        email = request.email.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise HTTPException(status_code=422, detail="Enter a valid Zoho Mail address.")
        app_password = request.app_password.strip()

        account: AccountInfo | None = None
        if x_account_id:
            account = account_manager.get_account(x_account_id)
            if account is None:
                raise HTTPException(status_code=404, detail="Unknown account.")
            if account.email.strip().lower() != email:
                raise HTTPException(status_code=400, detail="Zoho email must match the selected account.")

        try:
            connector = ZohoMailConnector(email_address=email, app_password=app_password, region=request.region)
            conn_info = connector.test_connection()
            raw_records = connector.fetch_sent_emails(request.limit)
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        account = account or account_manager.get_account_by_email(email)
        display_name = (request.display_name or (account and account.display_name) or email.split("@")[0]).strip()
        if account is None:
            account = account_manager.create_account(email=email, display_name=display_name, provider="zoho")
        acc_settings = runtime_settings.for_account(account.account_id)

        cred_payload = json.dumps({
            "email": email,
            "app_password": app_password,
            "region": request.region,
            "imap_host": conn_info.get("imap_host", connector.imap_host),
            "smtp_host": conn_info.get("smtp_host", connector.smtp_host),
        })
        cred_path = acc_settings.local_user_data_dir / "zoho_credentials.bin"
        try:
            cred_path.write_text(protect_secret(cred_payload, acc_settings.local_user_data_dir), encoding="utf-8")
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=500, detail="Could not save Zoho mailbox credentials.") from exc
        status = _ingest_sent_records(acc_settings, raw_records)
        updated = account_manager.update_account(
            account.account_id, display_name=display_name, provider="zoho", mailbox_connected=True
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Mailbox account no longer exists.")
        account_manager.set_active_account(account.account_id)
        if not ProfileStore(acc_settings).get_initial_sync_state()["initial_sync_completed"]:
            start_initial_sync(updated.account_id, runtime_settings, account_manager)
        return MailboxConnectResponse(
            account=updated.to_dict(),
            extracted_emails=status.extracted_emails,
            clean_emails_retained=status.clean_emails_retained,
            message=f"Zoho Mail ({request.region}) verified and Sent mail ingestion completed.",
        )

    @app.get("/api/auth/zoho/status", response_model=ZohoOAuthStatusResponse)
    def zoho_auth_status() -> ZohoOAuthStatusResponse:
        cfg = load_zoho_oauth_config(runtime_settings)
        redirect_uri = runtime_settings.zoho_oauth_redirect_uri
        if cfg:
            return ZohoOAuthStatusResponse(
                configured=True,
                region=cast(Any, cfg.get("region", "in")),
                redirect_uri=redirect_uri,
                message="Zoho Mail OAuth2 is configured.",
            )
        return ZohoOAuthStatusResponse(
            configured=False,
            region="in",
            redirect_uri=redirect_uri,
            message="Zoho OAuth2 credentials are not configured yet.",
        )

    @app.post("/api/auth/zoho/configure", response_model=ZohoOAuthStatusResponse)
    def zoho_auth_configure(request: ZohoOAuthConfigureRequest) -> ZohoOAuthStatusResponse:
        try:
            cfg = save_zoho_oauth_config(
                runtime_settings,
                client_id=request.client_id,
                client_secret=request.client_secret,
                region=request.region,
            )
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return ZohoOAuthStatusResponse(
            configured=True,
            region=cast(Any, cfg["region"]),
            redirect_uri=runtime_settings.zoho_oauth_redirect_uri,
            message="Zoho OAuth2 configuration saved.",
        )

    @app.post("/api/auth/zoho/start", response_model=ZohoAuthStartResponse)
    def zoho_auth_start(account_id: str | None = None) -> ZohoAuthStartResponse:
        cfg = load_zoho_oauth_config(runtime_settings)
        if cfg is None:
            raise HTTPException(status_code=400, detail="MISSING_ZOHO_OAUTH_CONFIG")
        state = secrets.token_urlsafe(24)
        redirect_uri = runtime_settings.zoho_oauth_redirect_uri
        auth_url = build_zoho_auth_url(cfg, redirect_uri=redirect_uri, state=state)
        _remember_flow(state, "zoho", account_id, redirect_uri, region=cfg.get("region", "in"))
        return ZohoAuthStartResponse(auth_url=auth_url, state=state, redirect_uri=redirect_uri)

    @app.get("/api/auth/zoho/callback")
    def zoho_auth_callback(
        background_tasks: BackgroundTasks,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> RedirectResponse:
        frontend = runtime_settings.frontend_url.rstrip("/")
        pending = _consume_flow(state, "zoho")
        if not pending:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=unknown_or_expired_state")
        if error or not code:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=authorization_denied")
        cfg = load_zoho_oauth_config(runtime_settings)
        if cfg is None:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=zoho_config_missing")
        try:
            tokens = exchange_zoho_code(
                cfg,
                code=code,
                redirect_uri=str(pending.get("redirect_uri") or runtime_settings.zoho_oauth_redirect_uri),
            )
            info = fetch_zoho_user_info(str(tokens["access_token"]), region=str(cfg.get("region", "in")))
        except ConnectorError:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=zoho_exchange_failed")

        email = str(info.get("email") or "").strip().lower()
        if not email:
            return RedirectResponse(url=f"{frontend}/workspace?auth=error&reason=no_email_returned")
        display_name = str(info.get("display_name") or email.split("@")[0])
        tokens["zoho_account_id"] = info.get("zoho_account_id", "")
        tokens["region"] = cfg.get("region", "in")

        return _finish_mailbox(pending, email, display_name, "zoho",
                               lambda settings: save_zoho_tokens(settings, tokens), background_tasks)

    # --- Account management -------------------------------------------------
    @app.get("/api/accounts", response_model=AccountListResponse)
    def list_accounts() -> AccountListResponse:
        """List every connected account and the active one."""
        accounts = account_manager.list_accounts()
        active = account_manager.get_active_account()
        return AccountListResponse(
            accounts=[account.to_dict() for account in accounts],
            active_account_id=active.account_id if active else None,
        )

    @app.post("/api/accounts/switch")
    def switch_account(request: AccountSwitchRequest) -> dict[str, Any]:
        """Mark an account as the active one (only one active at a time)."""
        account = account_manager.set_active_account(request.account_id)
        if account is None:
            raise HTTPException(status_code=404, detail=f"Unknown account '{request.account_id}'.")
        return account.to_dict()

    @app.delete("/api/accounts/{account_id}")
    def delete_account(account_id: str) -> dict[str, Any]:
        """Delete an account and all of its isolated data."""
        if not account_manager.delete_account(account_id):
            raise HTTPException(status_code=404, detail=f"Unknown account '{account_id}'.")
        return {"deleted": True, "account_id": account_id}

    # --- Onboarding ---------------------------------------------------------
    @app.post("/api/onboarding/initial-sync", response_model=InitialSyncStatusResponse)
    def trigger_initial_sync(
        force: bool = Query(default=False),
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> InitialSyncStatusResponse:
        """Start (idempotently) the background first-launch vector, persona, and inbox sync."""
        account, _ = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")
        state = start_initial_sync(account.account_id, runtime_settings, account_manager, force=force)
        return InitialSyncStatusResponse(**state)

    @app.get("/api/onboarding/initial-sync/status", response_model=InitialSyncStatusResponse)
    def get_initial_sync_status(
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> InitialSyncStatusResponse:
        """Return live first-launch sync progress for the active X-Account-ID."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")
        state = ProfileStore(acc_settings).get_initial_sync_state()
        return InitialSyncStatusResponse(**state)

    @app.post("/api/onboarding/connect-and-extract", response_model=OnboardingStatus)
    def connect_and_extract(
        request: OnboardingRequest, ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)
    ) -> OnboardingStatus:
        """Fetch Sent mail from the selected provider and retain cleaned local records."""
        _, acc_settings = ctx
        try:
            connector = _connector_from_request(request, acc_settings)
            raw_records = connector.fetch_sent_emails(request.limit)
            store = ProfileStore(acc_settings)
            status = _clean_and_persist(raw_records, store, acc_settings)
            return status.model_copy(update={"provider": request.provider})
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/onboarding/build-profile", response_model=UserStyleProfile)
    def build_profile(
        _: BuildProfileRequest | None = None,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> UserStyleProfile:
        """Build and persist a merged deterministic + local-Qwen profile from cleaned Sent mail."""
        _, acc_settings = ctx
        store = ProfileStore(acc_settings)
        cleaned = store.load_cleaned_emails()
        if not cleaned:
            raise HTTPException(status_code=404, detail="No cleaned Sent corpus found. Extract or demo-seed first.")
        metrics = compute_stylometry(cleaned)
        try:
            global_style_card = QwenStyleProfiler(acc_settings).profile(cleaned, metrics)
        except ProfilerUnavailable:
            sample = QwenStyleProfiler.select_diverse_sample(cleaned)
            global_style_card = QwenStyleProfiler._heuristic_profile(sample, metrics)
        profile = UserStyleProfile(
            profile_id=str(uuid.uuid4()),
            created_at=datetime.now(timezone.utc),
            deterministic_stylometry=metrics,
            global_style_card=global_style_card,
            corpus_statistics=store.corpus_statistics(cleaned),
        )
        store.save_profile(profile)
        if embedder is not None:
            try:
                LanceDBVectorStore(acc_settings).index_emails(cleaned, embedder)
            except Exception:
                pass
        return profile

    @app.get("/api/profile", response_model=UserStyleProfile)
    def get_profile(ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)) -> UserStyleProfile:
        """Return the active account's locally stored style profile."""
        _, acc_settings = ctx
        profile = ProfileStore(acc_settings).load_profile()
        if profile is None:
            raise HTTPException(status_code=404, detail="No profile has been built yet.")
        return profile

    @app.get("/api/profile/recipient-rules", response_model=ProfileRecipientRulesResponse)
    def list_recipient_rules(
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ProfileRecipientRulesResponse:
        """Return every per-recipient learned rule of the active account."""
        _, acc_settings = ctx
        store = ProfileStore(acc_settings)
        rules: list[dict[str, str]] = []
        for profile in store.list_recipient_profiles():
            for index, text in enumerate(profile.learned_rules_json):
                if not text:
                    continue
                rules.append(
                    {
                        "rule_id": ProfileStore.recipient_rule_id(profile.recipient_email, index),
                        "recipient_email": profile.recipient_email,
                        "text": text,
                    }
                )
        return ProfileRecipientRulesResponse(rules=rules)

    @app.patch("/api/profile/rules/{rule_id}", response_model=ProfileRuleResponse)
    def update_profile_rule(
        rule_id: str,
        rule_data: ProfileRuleUpdateRequest,
        scope: str | None = None,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ProfileRuleResponse:
        """Edit a learned rule (global or recipient scoped) for the active account."""
        _, acc_settings = ctx
        store = ProfileStore(acc_settings)
        resolved_scope, recipient_email, index = _resolve_rule_id(store, rule_id, scope)
        text = rule_data.text.strip()
        if not text:
            raise HTTPException(status_code=422, detail="Rule text cannot be empty.")
        if resolved_scope == "recipient":
            if recipient_email is None:
                raise HTTPException(status_code=400, detail="Recipient scope requires an email address.")
            updated = store.update_recipient_rule(recipient_email, index, text)
        else:
            updated = store.update_global_rule(index, text)
        if not updated:
            raise HTTPException(status_code=404, detail="Learned rule not found for this account.")
        return ProfileRuleResponse(rule_id=rule_id, text=text)

    @app.delete("/api/profile/rules/{rule_id}", response_model=ProfileRuleForgetResponse)
    def forget_profile_rule(
        rule_id: str,
        scope: str | None = None,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ProfileRuleForgetResponse:
        """Forget a learned rule (global or recipient scoped) for the active account."""
        _, acc_settings = ctx
        store = ProfileStore(acc_settings)
        resolved_scope, recipient_email, index = _resolve_rule_id(store, rule_id, scope)
        if resolved_scope == "recipient":
            if recipient_email is None:
                raise HTTPException(status_code=400, detail="Recipient scope requires an email address.")
            removed = store.delete_recipient_rule(recipient_email, index)
        else:
            removed = store.delete_global_rule(index)
        if not removed:
            raise HTTPException(status_code=404, detail="Learned rule not found for this account.")
        return ProfileRuleForgetResponse(forgotten=True, rule_id=rule_id)

    @app.post("/api/profile/reset", response_model=UserStyleProfile)
    def reset_profile(
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> UserStyleProfile:
        """Forget learned rules and restore corpus-derived stylometry for this account.

        Credentials, OAuth tokens, contacts and the cleaned corpus are preserved.
        """
        _, acc_settings = ctx
        store = ProfileStore(acc_settings)
        profile = store.load_profile()
        if profile is None:
            raise HTTPException(status_code=404, detail="No profile has been built yet.")
        store.clear_learned_rules()
        # Reload: the in-memory copy still carries the rules we just cleared.
        profile = store.load_profile() or profile
        cleaned = store.load_cleaned_emails()
        if cleaned:
            try:
                profile.deterministic_stylometry = compute_stylometry(cleaned)
            except Exception:
                pass
        # Corpus statistics describe the sent corpus, not the learned rules: keep them.
        store.save_profile(profile)
        return profile

    @app.get("/api/pilot/metrics", response_model=PilotMetricsResponse)
    def get_pilot_metrics(
        x_account_id: str | None = Depends(account_header),
    ) -> PilotMetricsResponse:
        """Return strictly local, PII-free aggregate usage counts for one account."""
        if not x_account_id or not x_account_id.strip():
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")
        _, acc_settings = _resolve_account(x_account_id.strip())
        store = ProfileStore(acc_settings)
        metrics = store.compute_pilot_metrics(acc_settings.chat_sessions_path)
        return PilotMetricsResponse(**metrics)

    @app.get("/api/contacts")
    def list_contacts(ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)) -> dict[str, Any]:
        """Return the active account's resolved contacts."""
        _, acc_settings = ctx
        try:
            resolver = ContactResolver(acc_settings.contacts_path)
            contacts = resolver.list_contacts()
            return {"contacts": [c.to_dict() for c in contacts]}
        except Exception:
            return {"contacts": []}

    @app.post("/api/onboarding/demo-seed", response_model=OnboardingStatus)
    def demo_seed() -> OnboardingStatus:
        """Create the two demo accounts and seed each from a local JSON fixture.

        Runs without OAuth credentials or an X-Account-ID header so a fresh install can
        be exercised end-to-end. The first demo account is left active.
        """
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "demo_sent_emails.json"
        records = [RawSentEmail.model_validate(item) for item in json.loads(fixture_path.read_text(encoding="utf-8"))]

        last_status: OnboardingStatus | None = None
        created_ids: list[str] = []
        total_extracted = 0
        total_clean = 0
        total_dropped = 0
        for spec in DEMO_ACCOUNTS:
            account = account_manager.get_account_by_email(spec["email"])
            if account is None:
                account = account_manager.create_account(
                    email=spec["email"], display_name=spec["display_name"], provider="gmail"
                )
            created_ids.append(account.account_id)
            acc_settings = runtime_settings.for_account(account.account_id)
            status = _clean_and_persist(records, ProfileStore(acc_settings), acc_settings)
            last_status = status
            total_extracted += status.extracted_emails
            total_clean += status.clean_emails_retained
            total_dropped += status.dropped_emails

        if created_ids:
            account_manager.set_active_account(created_ids[0])

        if last_status is None:  # pragma: no cover - DEMO_ACCOUNTS is never empty
            raise HTTPException(status_code=500, detail="No demo accounts configured.")
        return last_status.model_copy(
            update={
                "provider": "demo",
                "extracted_emails": total_extracted,
                "clean_emails_retained": total_clean,
                "dropped_emails": total_dropped,
            }
        )

    # --- Tier 2: Retrieval endpoints ---------------------------------------
    @app.post("/api/retrieval/reindex", response_model=ReindexResponse)
    def reindex(
        _: ReindexRequest | None = None,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ReindexResponse:
        """Re-index all cleaned emails into the account's LanceDB vector store."""
        _, acc_settings = ctx
        cleaned = ProfileStore(acc_settings).load_cleaned_emails()
        if not cleaned:
            raise HTTPException(status_code=404, detail="No cleaned corpus found. Extract or demo-seed first.")
        if embedder is None:
            raise HTTPException(status_code=503, detail="Embedder unavailable: sentence-transformers not installed.")
        try:
            embedder.load()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Embedder unavailable: {exc}") from exc
        indexed = LanceDBVectorStore(acc_settings).index_emails(cleaned, embedder, force_recreate=True)
        return ReindexResponse(indexed_count=indexed, table_name=acc_settings.lancedb_table_name)

    @app.post("/api/retrieval/search", response_model=RetrieveResponse)
    def search(
        request: RetrieveRequest, ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)
    ) -> RetrieveResponse:
        """Search for few-shot examples using semantic similarity with time-decayed reranking."""
        _, acc_settings = ctx
        if embedder is None:
            raise HTTPException(status_code=503, detail="Embedder unavailable: sentence-transformers not installed.")
        try:
            embedder.load()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Embedder unavailable: {exc}") from exc
        vector_store = LanceDBVectorStore(acc_settings)
        examples = vector_store.retrieve_few_shot_examples(
            embedder=embedder,
            recipient_email=request.recipient_email,
            recipient_domain=request.recipient_domain,
            query_text=request.query_text,
            k=request.k,
            min_word_count=request.min_word_count,
            target_audience_mode=request.audience_mode or "1on1_private",
        )
        clean_examples = [
            {k: v for k, v in ex.items() if k in RetrievedExample.model_fields} for ex in examples
        ]
        return RetrieveResponse(
            examples=[RetrievedExample(**ex) for ex in clean_examples],
            total_indexed=vector_store.count(),
        )

    # --- Tier 3: Generation endpoint with audience topology -----------------
    @app.post("/api/draft/generate", response_model=DraftResponse)
    def generate_draft(
        request: DraftRequest, ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)
    ) -> DraftResponse:
        """Generate a personalized email draft using the fine-tuned Qwen model with audience topology."""
        account, acc_settings = ctx
        store = ProfileStore(acc_settings)
        profile = store.load_profile()
        if profile is None:
            raise HTTPException(status_code=404, detail="No profile has been built yet. Run /api/onboarding/build-profile first.")
        if embedder is None:
            raise HTTPException(status_code=503, detail="Embedder unavailable: sentence-transformers not installed.")
        try:
            embedder.load()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Embedder unavailable: {exc}") from exc

        to_recipients = [request.recipient_email] if request.recipient_email else []
        cc_recipients = request.cc or []
        bcc_recipients = request.bcc or []
        query_text = " ".join([request.incoming_context or "", request.intent_bullets]).strip()

        # Deterministic policy resolution happens BEFORE the model is prompted.
        context = _build_resolution_context(
            acc_settings,
            _resolution_account_id(account, acc_settings),
            to_recipients,
            cc_recipients,
            bcc_recipients,
            store,
            query_text=query_text,
            current_instructions=request.current_instructions or "",
        )

        try:
            draft = QwenDrafter(acc_settings).generate_draft(
                profile=profile,
                cleaned_emails=store.load_cleaned_emails(),
                intent_bullets=request.intent_bullets,
                recipient_email=request.recipient_email,
                incoming_context=request.incoming_context,
                model_name=request.model_name,
                cc_recipients=cc_recipients,
                bcc_recipients=bcc_recipients,
                recipient_profiles={
                    email.lower(): rp
                    for email in to_recipients + cc_recipients
                    if email and (rp := store.get_recipient_profile(email)) is not None
                },
                context=context,
                author_display_name=(account.display_name if account else ""),
            )
        except DrafterUnavailable:
            # Offline installs still get a deterministic, clearly-shaped skeleton draft
            # rather than a hard failure, mirroring the chat-turn fallback path.
            draft = _fallback_draft(
                profile, _first_name_from_email(request.recipient_email), request.intent_bullets
            )

        clean_examples = [
            {k: v for k, v in ex.items() if k in RetrievedExample.model_fields}
            for ex in context["examples"][:3]
        ]
        store.record_pilot_event("draft_generated", audience_type=str(context["audience_type"]))

        return DraftResponse(
            draft=draft,
            model_used=acc_settings.model_name,
            retrieved_examples=[RetrievedExample(**ex) for ex in clean_examples],
            profile_id=profile.profile_id,
            audience_type=cast(Any, str(context["audience_type"])),
            resolution_meta=dict(context["resolution_meta"]),
        )

    @app.post("/api/draft/tweak", response_model=DraftTweakResponse)
    def tweak_draft(
        request: DraftTweakRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> DraftTweakResponse:
        """Revise a pending draft in place, preserving its staged envelope and thread."""
        account, acc_settings = ctx
        revised, _ = _revise_staged_draft(
            acc_settings, request, _resolution_account_id(account, acc_settings)
        )
        return DraftTweakResponse(**revised)

    @app.get("/api/draft/{draft_id}", response_model=StagedDraftDetailResponse)
    def get_staged_draft(
        draft_id: str, ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)
    ) -> StagedDraftDetailResponse:
        """Load a staged draft by id for the current account (workspace deep link)."""
        _, acc_settings = ctx
        store = ProfileStore(acc_settings)
        pending = store.load_pending_draft(draft_id)
        if pending is None:
            raise HTTPException(status_code=404, detail="Staged draft not found for this account.")
        envelope = dict(pending.get("request") or {})
        resolution_meta = dict(pending.get("resolution_meta") or envelope.get("resolution_meta") or {})
        audience_type = str(pending.get("audience_type") or envelope.get("audience_type") or "1on1_private")
        if audience_type not in ("1on1_private", "group_cc", "broadcast_bcc"):
            audience_type = "1on1_private"
        return StagedDraftDetailResponse(
            draft_id=draft_id,
            status="PENDING_REVIEW",
            to=[str(item) for item in (envelope.get("to") or [])],
            cc=[str(item) for item in (envelope.get("cc") or [])],
            bcc=[str(item) for item in (envelope.get("bcc") or [])],
            subject=str(envelope.get("subject") or ""),
            body=str(pending.get("draft") or ""),
            audience_type=cast(Any, audience_type),
            resolution_meta=resolution_meta,
            model_used=acc_settings.model_name or "",
            review_reason="",
        )

    @app.patch("/api/draft/{draft_id}", response_model=DraftUpdateResponse)
    def update_staged_draft(
        draft_id: str,
        request: DraftUpdateRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> DraftUpdateResponse:
        """Persist edits to a staged draft so "Save draft" survives a reload."""
        account, acc_settings = ctx
        store = ProfileStore(acc_settings)
        pending = store.load_pending_draft(draft_id)
        if pending is None:
            raise HTTPException(status_code=404, detail="Staged draft not found for this account.")
        envelope = dict(pending.get("request") or {})
        if request.to is not None:
            envelope["to"] = request.to
        if request.cc is not None:
            envelope["cc"] = request.cc
        if request.bcc is not None:
            envelope["bcc"] = request.bcc
        if request.subject is not None:
            envelope["subject"] = request.subject
        body = request.body if request.body is not None else pending.get("draft", "")

        # Live recipient edits must recompute the audience & explainability
        # deterministically so the pill, explainability card, staged draft and
        # chat snapshot never disagree.
        to_list = [str(item) for item in (envelope.get("to") or []) if str(item).strip()]
        cc_list = [str(item) for item in (envelope.get("cc") or []) if str(item).strip()]
        bcc_list = [str(item) for item in (envelope.get("bcc") or []) if str(item).strip()]
        subject_text = str(envelope.get("subject") or "")
        context = _build_resolution_context(
            acc_settings,
            _resolution_account_id(account, acc_settings),
            to_list,
            cc_list,
            bcc_list,
            store,
            query_text=f"{subject_text} {body}".strip(),
            current_instructions=str(envelope.get("intent_bullets") or ""),
        )
        audience_type = str(context["audience_type"])
        resolution_meta = dict(context["resolution_meta"])
        envelope["audience_type"] = audience_type
        envelope["resolution_meta"] = resolution_meta
        store.update_pending_draft(
            draft_id, envelope, body,
            audience_type=audience_type, resolution_meta=resolution_meta,
        )
        # Keep the chat draft card in sync so the session view matches the saved draft.
        sessions = ChatSessionStore(acc_settings.chat_sessions_path)
        card = sessions.update_draft_card_by_draft_id(
            draft_id,
            subject=str(envelope.get("subject") or ""),
            body=body,
            status="DRAFT",
            to=list(envelope.get("to") or []),
            cc=list(envelope.get("cc") or []),
            bcc=list(envelope.get("bcc") or []),
            audience_type=audience_type,
            resolution_meta=resolution_meta,
        )
        updated_at = str((card or {}).get("updated_at") or datetime.now(timezone.utc).isoformat())
        return DraftUpdateResponse(
            draft_id=draft_id,
            updated_at=updated_at,
            audience_type=cast(Any, audience_type),
            resolution_meta=resolution_meta,
        )

    @app.delete("/api/draft/{draft_id}", response_model=DraftDeleteResponse)
    def discard_staged_draft(
        draft_id: str,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> DraftDeleteResponse:
        """Discard a staged draft so "Discard" survives a reload."""
        _, acc_settings = ctx
        store = ProfileStore(acc_settings)
        pending = store.load_pending_draft(draft_id)
        if pending is None:
            raise HTTPException(status_code=404, detail="Staged draft not found for this account.")
        store.record_pilot_event(
            "draft_discarded",
            audience_type=str(pending.get("audience_type") or "1on1_private"),
            draft_id=draft_id,
        )
        store.delete_pending_draft(draft_id)
        sessions = ChatSessionStore(acc_settings.chat_sessions_path)
        sessions.delete_draft_card_by_draft_id(draft_id)
        return DraftDeleteResponse(deleted=True, draft_id=draft_id)

    # --- Tier 4: Autonomous dispatch endpoints ------------------------------
    @app.post("/api/email/dispatch", response_model=DispatchResponse)
    def dispatch_email(
        request: DispatchRequest, ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)
    ) -> DispatchResponse:
        """Autonomous email dispatch with first-recipient gate."""
        _, acc_settings = ctx
        return Dispatcher(
            acc_settings,
            connector_factory=lambda: _connector_for_account(acc_settings),
        ).dispatch(request)

    def _run_approve_and_learn(
        acc_settings: Settings, request: ApproveAndLearnRequest
    ) -> ApproveAndLearnResponse:
        """Shared dispatch + style-learning pipeline for UI and MCP send."""
        learner = StyleLearner(
            acc_settings,
            connector_factory=lambda: _connector_for_account(acc_settings),
        )
        return learner.approve_and_learn(request)

    @app.post("/api/email/approve-and-learn", response_model=ApproveAndLearnResponse)
    def approve_and_learn(
        request: ApproveAndLearnRequest, ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)
    ) -> ApproveAndLearnResponse:
        """Approve a pending draft and extract style rules from user edits."""
        _, acc_settings = ctx
        return _run_approve_and_learn(acc_settings, request)

    # --- Read-only Inbox threads & manual thread-aware reply drafting -------
    def _build_incoming_thread_context(messages: list[dict[str, Any]], max_chars: int = 2200) -> str:
        """Build a concise chronological thread digest bounded for the 4096-token window."""
        if not messages:
            return ""
        tail = messages[-5:]
        chunks: list[str] = []
        for msg in tail:
            sender = msg.get("from_name") or msg.get("from_email") or "Unknown"
            sender_email = msg.get("from_email") or ""
            date_str = msg.get("date") or ""
            body = re.sub(r"\n{3,}", "\n\n", (msg.get("body_text") or "").strip())
            if len(body) > 550:
                body = body[:550].rstrip() + "..."
            header_line = f"From: {sender} <{sender_email}>" if sender_email else f"From: {sender}"
            if date_str:
                header_line += f" | Date: {date_str}"
            chunks.append(f"{header_line}\n{body}")
        joined = "\n\n---\n\n".join(chunks)
        if len(joined) > max_chars:
            joined = "...\n" + joined[-max_chars:]
        return joined

    def _resolve_reply_targets(
        messages: list[dict[str, Any]],
        thread_subject: str,
        self_email: str,
        reply_mode: str,
    ) -> dict[str, Any]:
        """Compute To, Cc, Subject, In-Reply-To, and References for a manual reply."""
        self_norm = (self_email or "").strip().lower()
        latest_msg = messages[-1]
        latest_external = next(
            (m for m in reversed(messages) if (m.get("from_email") or "").strip().lower() != self_norm),
            latest_msg,
        )

        def _dedup(addrs: list[str], exclude: set[str]) -> list[str]:
            out: list[str] = []
            for addr in addrs:
                clean = str(addr or "").strip().lower()
                if clean and "@" in clean and clean not in exclude and clean not in out:
                    out.append(clean)
            return out

        sender_email = (latest_external.get("from_email") or "").strip().lower()
        exclude_self = {self_norm} if self_norm else set()

        if reply_mode == "reply_all":
            to_candidates = ([sender_email] if sender_email and sender_email != self_norm else []) + list(
                latest_external.get("to") or []
            )
            to_emails = _dedup(to_candidates, exclude_self)
            cc_emails = _dedup(list(latest_external.get("cc") or []), exclude_self | set(to_emails))
        else:
            to_emails = _dedup([sender_email] if sender_email else list(latest_external.get("to") or []), exclude_self)
            cc_emails = []

        if not to_emails:
            fallback_addrs: list[str] = []
            for m in reversed(messages):
                fallback_addrs.extend([m.get("from_email", ""), *(m.get("to") or [])])
            to_emails = _dedup(fallback_addrs, exclude_self)[:1]

        in_reply_to = str(latest_external.get("message_id") or latest_msg.get("message_id") or "").strip()
        existing_refs = [str(r).strip() for r in (latest_external.get("references") or []) if str(r).strip()]
        references: list[str] = []
        for ref in [*existing_refs, in_reply_to]:
            if ref and ref not in references:
                references.append(ref)

        base_subject = (thread_subject or latest_external.get("subject") or "").strip()
        if base_subject.lower().startswith("re:"):
            reply_subject = base_subject
        elif base_subject:
            reply_subject = f"Re: {base_subject}"
        else:
            reply_subject = "Re:"

        return {
            "latest_external": latest_external,
            "to": to_emails,
            "cc": cc_emails,
            "subject": reply_subject,
            "in_reply_to": in_reply_to,
            "references": references,
        }

    # --- MCP privacy settings & audit endpoints (account-scoped) ------------
    @app.get("/api/mcp/settings", response_model=McpSettingsResponse)
    def get_mcp_settings(
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> McpSettingsResponse:
        _, acc_settings = ctx
        return McpSettingsResponse(**ProfileStore(acc_settings).get_mcp_settings())

    @app.patch("/api/mcp/settings", response_model=McpSettingsResponse)
    def update_mcp_settings_api(
        request: McpSettingsUpdateRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> McpSettingsResponse:
        _, acc_settings = ctx
        updated = ProfileStore(acc_settings).update_mcp_settings(
            send_policy=request.send_policy,
            black_box_mode=request.black_box_mode,
        )
        return McpSettingsResponse(**updated)

    @app.get("/api/mcp/audit", response_model=McpAuditListResponse)
    def get_mcp_audit(
        limit: int = Query(default=30, ge=1, le=200),
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> McpAuditListResponse:
        _, acc_settings = ctx
        entries = ProfileStore(acc_settings).list_mcp_audit(limit=limit)
        return McpAuditListResponse(
            entries=[McpAuditEntry(**row) for row in entries],
            count=len(entries),
        )

    @app.get("/api/mcp/client-config")
    def get_mcp_client_config() -> dict[str, Any]:
        """Read-only MCP host configuration; requires no account and holds no secrets."""
        return build_mcp_client_config()

    # --- Phase 2 Privacy-Enclave MCP bridge (gated send, Black Box) --------
    # Mounted after the shared pipeline and reply helpers so the MCP surface
    # reuses the exact same account scoping, retrieval, resolution, reply
    # envelope, and drafting code as the UI without duplicating them.
    app.include_router(
        create_mcp_router(
            account_ctx=account_ctx,
            account_manager=account_manager,
            runtime_settings=runtime_settings,
            build_resolution_context=_build_resolution_context,
            revise_staged_draft=_revise_staged_draft,
            fallback_draft=_fallback_draft,
            first_name_from_email=_first_name_from_email,
            build_incoming_thread_context=_build_incoming_thread_context,
            resolve_reply_targets=_resolve_reply_targets,
            inbox_connector_for_account=_inbox_connector_for_account,
            approve_and_learn=_run_approve_and_learn,
        )
    )

    @app.get("/api/inbox/threads", response_model=InboxThreadListResponse)
    def list_inbox_threads(
        limit: int = Query(default=25, ge=1, le=100),
        refresh: bool = Query(default=False),
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> InboxThreadListResponse:
        """Read-only fetch of recent INBOX threads scoped to X-Account-ID."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")
        store = ProfileStore(acc_settings)
        if not refresh:
            cached = store.load_inbox_threads_cache(limit=limit)
            if cached:
                return InboxThreadListResponse(threads=[InboxThreadSummary(**t) for t in cached])
        try:
            connector = _inbox_connector_for_account(acc_settings)
            raw_threads = connector.fetch_inbox_threads(limit=limit)
            if raw_threads:
                store.save_inbox_threads_cache(raw_threads)
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Unable to fetch inbox threads: {exc}") from exc
        return InboxThreadListResponse(
            threads=[InboxThreadSummary(**t) for t in raw_threads]
        )

    @app.get("/api/inbox/threads/{thread_id}", response_model=InboxThreadDetailResponse)
    def get_inbox_thread(
        thread_id: str,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> InboxThreadDetailResponse:
        """Read-only fetch of full chronological messages in one INBOX thread."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")
        try:
            connector = _inbox_connector_for_account(acc_settings)
            detail = connector.fetch_thread_messages(thread_id)
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Unable to fetch inbox thread: {exc}") from exc
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Inbox thread '{thread_id}' not found.")
        return InboxThreadDetailResponse(
            thread_id=detail["thread_id"],
            subject=detail.get("subject", ""),
            participants=detail.get("participants", []),
            messages=[InboxThreadMessage(**m) for m in detail.get("messages", [])],
        )

    @app.post("/api/inbox/threads/{thread_id}/draft-reply", response_model=DraftReplyResponse)
    def draft_inbox_reply(
        thread_id: str,
        request: DraftReplyRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> DraftReplyResponse:
        """Generate a manual, personalized reply for an opened thread and stage as PENDING_REVIEW."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")

        store = ProfileStore(acc_settings)
        profile = store.load_profile()
        if profile is None:
            raise HTTPException(
                status_code=404,
                detail="No style profile has been built yet. Complete mailbox onboarding first.",
            )

        try:
            connector = _inbox_connector_for_account(acc_settings)
            detail = connector.fetch_thread_messages(thread_id)
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Unable to load inbox thread: {exc}") from exc

        if detail is None or not detail.get("messages"):
            raise HTTPException(status_code=404, detail=f"Inbox thread '{thread_id}' not found.")

        messages = detail["messages"]
        resolved = _resolve_reply_targets(
            messages=messages,
            thread_subject=detail.get("subject", ""),
            self_email=account.email,
            reply_mode=request.reply_mode,
        )
        to_emails: list[str] = resolved["to"]
        cc_emails: list[str] = resolved["cc"]
        if not to_emails:
            raise HTTPException(status_code=422, detail="Could not resolve an external recipient to reply to.")

        latest_ext = resolved["latest_external"]
        incoming_context = _build_incoming_thread_context(messages)
        instruction = (request.instruction or "").strip()
        intent_bullets = (
            instruction
            if instruction
            else f"Write a concise, helpful reply to {latest_ext.get('from_name') or to_emails[0]} addressing their latest message."
        )
        query_text = " ".join(
            part for part in (detail.get("subject", ""), (latest_ext.get("body_text") or "")[:600], instruction) if part
        ).strip()

        resolution_context = _build_resolution_context(
            acc_settings,
            _resolution_account_id(account, acc_settings),
            to_emails,
            cc_emails,
            [],
            store,
            query_text=query_text,
            current_instructions=instruction,
            k=5,
        )
        audience_type = str(resolution_context["audience_type"])
        resolution_meta = dict(resolution_context["resolution_meta"])

        recipient_profiles_objs: dict[str, Any] = {}
        recipient_profiles_data: dict[str, Any] = {}
        for email_addr in to_emails + cc_emails:
            rp = store.get_recipient_profile(email_addr)
            if rp is not None:
                recipient_profiles_objs[email_addr.lower()] = rp
                recipient_profiles_data[email_addr.lower()] = rp.model_dump(mode="json")

        review_reasons = ["manual review required before sending thread reply"]
        try:
            draft_body = QwenDrafter(acc_settings).generate_draft(
                profile=profile,
                cleaned_emails=store.load_cleaned_emails(),
                intent_bullets=intent_bullets,
                recipient_email=to_emails[0],
                incoming_context=incoming_context,
                cc_recipients=cc_emails,
                bcc_recipients=[],
                recipient_profiles=recipient_profiles_objs,
                context=resolution_context,
                author_display_name=(account.display_name if account else ""),
            )
        except DrafterUnavailable as exc:
            review_reasons.append(f"drafting model unavailable ({exc})")
            draft_body = _fallback_draft(profile, _first_name_from_email(to_emails[0]), intent_bullets)

        draft_id = str(uuid.uuid4())
        request_payload = {
            "to": to_emails,
            "cc": cc_emails,
            "bcc": [],
            "subject": resolved["subject"],
            "intent_bullets": intent_bullets,
            "provider": account.provider,
            "thread_id": thread_id,
            "in_reply_to": resolved["in_reply_to"],
            "references": resolved["references"],
            "reply_mode": request.reply_mode,
            "audience_type": audience_type,
            "resolution_meta": resolution_meta,
        }
        with transaction(acc_settings.sqlite_path) as connection:
            connection.execute(
                """
                INSERT INTO pending_drafts (
                    draft_id, profile_id, request_json, draft, created_at,
                    recipient_profiles_json, audience_type, resolution_meta_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    profile.profile_id,
                    json.dumps(request_payload),
                    draft_body,
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(recipient_profiles_data),
                    audience_type,
                    json.dumps(resolution_meta),
                ),
            )
        store.record_pilot_event("inbox_reply_drafted", audience_type=audience_type, draft_id=draft_id)

        clean_examples = [
            {k: v for k, v in ex.items() if k in RetrievedExample.model_fields}
            for ex in (resolution_context.get("examples") or [])[:3]
        ]
        review_reason = "; ".join(review_reasons)
        warnings = [
            {
                "id": f"reply-review-{idx}",
                "severity": "warning",
                "title": "Review required",
                "detail": reason,
            }
            for idx, reason in enumerate(review_reasons)
        ]

        return DraftReplyResponse(
            draft_id=draft_id,
            id=draft_id,
            status="PENDING_REVIEW",
            to=to_emails,
            cc=cc_emails,
            bcc=[],
            subject=resolved["subject"],
            body=draft_body,
            thread_id=thread_id,
            in_reply_to=resolved["in_reply_to"],
            references=resolved["references"],
            audience_type=cast(Any, audience_type),
            resolution_meta=resolution_meta,
            retrieved_examples=[RetrievedExample(**ex) for ex in clean_examples],
            model_used=acc_settings.model_name or "",
            review_reason=review_reason,
            warnings=warnings,
        )

    # --- Chat sessions ------------------------------------------------------
    @app.get("/api/chat/sessions", response_model=ChatSessionListResponse)
    def list_chat_sessions(
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ChatSessionListResponse:
        """List chat sessions for the resolved account, newest first."""
        account, acc_settings = ctx
        if account is None:
            return ChatSessionListResponse(sessions=[])
        sessions = ChatSessionStore(acc_settings.chat_sessions_path).list_sessions(account.account_id)
        return ChatSessionListResponse(sessions=[ChatSessionSummary.model_validate(s) for s in sessions])

    @app.post("/api/chat/sessions", response_model=ChatSessionSummary)
    def create_chat_session(
        request: ChatSessionCreateRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ChatSessionSummary:
        """Create a new chat session for the resolved account."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required to create a session.")
        session = ChatSessionStore(acc_settings.chat_sessions_path).create_session(
            account.account_id, title=request.title
        )
        return ChatSessionSummary.model_validate(session)

    @app.get("/api/chat/sessions/{session_id}", response_model=ChatSessionDetailResponse)
    def get_chat_session(
        session_id: str, ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)
    ) -> ChatSessionDetailResponse:
        """Return a session with its messages and draft cards."""
        _, acc_settings = ctx
        detail = ChatSessionStore(acc_settings.chat_sessions_path).get_session(session_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Session not found.")
        for card in detail.get("draft_cards", []):
            card.setdefault("warnings", [])
            card.setdefault("retrieved_examples", [])
            card.setdefault("model_used", "")
            card.setdefault("review_reason", "")
        return ChatSessionDetailResponse(**detail)

    @app.patch("/api/chat/sessions/{session_id}", response_model=ChatSessionSummary)
    def rename_chat_session(
        session_id: str,
        rename_data: ChatSessionRenameRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ChatSessionSummary:
        """Rename a chat session and mark title as custom (user-set)."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")
        sessions = ChatSessionStore(acc_settings.chat_sessions_path)
        # Verify session belongs to this account
        session = sessions.get_session_summary(session_id)
        if session is None or session["account_id"] != account.account_id:
            raise HTTPException(status_code=404, detail="Session not found for this account.")
        # Trim and validate title
        new_title = rename_data.title.strip()
        if not new_title:
            raise HTTPException(status_code=422, detail="Title cannot be empty.")
        if len(new_title) > 100:
            raise HTTPException(status_code=422, detail="Title exceeds 100 characters.")
        # Update title and mark as custom
        sessions.update_session_title(session_id, new_title, is_custom=True)
        updated = sessions.get_session_summary(session_id)
        return ChatSessionSummary.model_validate(updated)

    @app.patch("/api/chat/sessions/{session_id}/pin", response_model=ChatSessionSummary)
    def pin_chat_session(
        session_id: str,
        pin_data: SessionPinRequest,
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ChatSessionSummary:
        """Pin or unpin a session for the active account (idempotent)."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")
        sessions = ChatSessionStore(acc_settings.chat_sessions_path)
        summary = sessions.get_session_summary(session_id)
        if summary is None or summary["account_id"] != account.account_id:
            raise HTTPException(status_code=404, detail="Session not found for this account.")
        sessions.set_session_pinned(session_id, pin_data.pinned)
        updated = sessions.get_session_summary(session_id)
        if updated is None:
            raise HTTPException(status_code=404, detail="Session not found for this account.")
        return ChatSessionSummary.model_validate(updated)

    @app.delete("/api/chat/sessions/{session_id}")
    def delete_chat_session(
        session_id: str, ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx)
    ) -> dict[str, Any]:
        """Delete a chat session, its messages, and associated drafts."""
        account, acc_settings = ctx
        if account is None:
            raise HTTPException(status_code=400, detail="X-Account-ID header is required.")
        sessions = ChatSessionStore(acc_settings.chat_sessions_path)
        # Verify session belongs to this account
        session = sessions.get_session_summary(session_id)
        if session is None or session["account_id"] != account.account_id:
            raise HTTPException(status_code=404, detail="Session not found for this account.")
        # Delete session (cascades to messages and draft_cards via delete_session)
        deleted = sessions.delete_session(session_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Session not found.")
        return {"deleted": True, "session_id": session_id}

    @app.post("/api/chat/turn", response_model=ChatTurnResponse)
    def chat_turn(
        request: ChatTurnRequest,
        x_account_id: str | None = Depends(account_header),
        ctx: tuple[AccountInfo | None, Settings] = Depends(account_ctx),
    ) -> ChatTurnResponse:
        """Parse NL -> resolve contacts -> RAG -> draft -> first-recipient gate."""
        account, acc_settings = ctx
        # The X-Account-ID header is authoritative: when it resolves to a valid
        # account, a conflicting account_id in the body is rejected instead of
        # switching stores. Without a header the body may still select one.
        if request.account_id and request.account_id != (account.account_id if account else None):
            if x_account_id:
                raise HTTPException(
                    status_code=403,
                    detail="account_id in the body conflicts with the X-Account-ID header.",
                )
            resolved = account_manager.get_account(request.account_id)
            if resolved is None:
                raise HTTPException(status_code=404, detail=f"Unknown account '{request.account_id}'.")
            account = resolved
            acc_settings = runtime_settings.for_account(resolved.account_id)
        if account is None:
            raise HTTPException(
                status_code=400,
                detail="X-Account-ID header (or account_id in the body) is required.",
            )

        store = ProfileStore(acc_settings)
        sessions = ChatSessionStore(acc_settings.chat_sessions_path)

        if request.session_id:
            session = sessions.get_session_summary(request.session_id)
            if session is not None and session["account_id"] != account.account_id:
                raise HTTPException(status_code=404, detail="Session not found for this account.")
            if session is None:
                session = sessions.create_session(account.account_id, session_id=request.session_id)
        else:
            session = sessions.create_session(account.account_id, title=request.user_message[:60])
        session_id = session["session_id"]

        # Check for pending clarification FIRST, before appending the user message
        pending_clarification = sessions.get_pending_clarification(session_id)
        if pending_clarification:
            # User is responding to a clarification request - try to extract email mapping
            name, email = _extract_email_from_clarification(request.user_message)
            if name and email:
                # Upsert the new contact into the account's contacts registry
                resolver = ContactResolver(acc_settings.contacts_path)
                try:
                    if resolver.is_empty():
                        resolver.rebuild_from_emails(store.load_cleaned_emails())
                except Exception:
                    pass
                
                contact = Contact(
                    email=email.lower(),
                    full_name=name.title(),
                    first_name=name.split()[0] if name.split() else "",
                    last_name=name.split()[-1] if len(name.split()) > 1 else "",
                    company_domain=email.split("@")[-1] if "@" in email else "",
                    interaction_count=0,
                    last_seen="",
                )
                resolver.upsert_contact(contact)

                # Merge the resolved contact into the pending clarification payload
                unresolved_names = pending_clarification.get("unresolved_names", [])
                resolved_to = pending_clarification.get("to", [])
                resolved_cc = pending_clarification.get("cc", [])
                resolved_bcc = pending_clarification.get("bcc", [])

                # Add the newly resolved email to the appropriate recipient list
                # Determine which field the unresolved name was for
                target_field = pending_clarification.get("target_field", "to")
                if target_field == "to":
                    resolved_to.append(email.lower())
                elif target_field == "cc":
                    resolved_cc.append(email.lower())
                elif target_field == "bcc":
                    resolved_bcc.append(email.lower())

                # Clear pending clarification
                sessions.clear_pending_clarification(session_id)

                # Now proceed with the merged intent to generate the draft immediately
                # Use the stored intent_bullets, subject_hint, and action from pending_clarification
                parsed = {
                    "action": pending_clarification.get("action", "send"),
                    "to_names": resolved_to,
                    "cc_names": resolved_cc,
                    "bcc_names": resolved_bcc,
                    "subject_hint": pending_clarification.get("subject_hint", ""),
                    "intent_bullets": pending_clarification.get("intent_bullets", ""),
                    "source": "clarification_resolved",
                }

                # Append user message and assistant response for this clarification turn
                sessions.append_message(session_id, "user", request.user_message)
                sessions.append_message(
                    session_id,
                    "assistant",
                    f"Got it — saved {name} <{email}>. Generating your draft now.",
                    metadata={"status": "CLARIFICATION_RESOLVED"},
                )

                # Continue to resolution and drafting below with the merged parsed intent
            else:
                # Could not extract email - append message and re-ask
                sessions.append_message(session_id, "user", request.user_message)
                message = "I couldn't extract an email address from your response. Please provide the email address (e.g., 'jatin@example.com' or 'jatin's email is jatin@example.com')."
                sessions.append_message(session_id, "assistant", message, metadata={"status": "NEEDS_CLARIFICATION"})
                return ChatTurnResponse(
                    session_id=session_id,
                    status="NEEDS_CLARIFICATION",
                    assistant_message=message,
                    parsed={},
                    resolutions={},
                )
        else:
            # No pending clarification - normal flow
            sessions.append_message(session_id, "user", request.user_message)

        pending_draft_id = sessions.latest_pending_draft_id(session_id)
        if pending_draft_id and _looks_like_draft_tweak(request.user_message):
            revised, card = _revise_staged_draft(
                acc_settings,
                DraftTweakRequest(
                    draft_id=pending_draft_id,
                    tweak_instruction=request.user_message,
                ),
                _resolution_account_id(account, acc_settings),
            )
            if card is None:
                raise HTTPException(status_code=404, detail="The staged chat draft card was not found.")
            card["subject"] = revised["subject"]
            card["body"] = revised["body"]
            card["audience_type"] = revised["audience_type"]
            card["resolution_meta"] = revised["resolution_meta"]
            review_reason = "Revised draft is ready for review before sending."
            card["warnings"] = [{
                "id": "review-revised-draft",
                "severity": "warning",
                "title": "Review required",
                "detail": review_reason,
            }]
            card["retrieved_examples"] = []
            card["model_used"] = acc_settings.model_name
            card["review_reason"] = review_reason
            assistant_message = "Updated the pending draft. Review the revision before sending."
            sessions.append_message(
                session_id,
                "assistant",
                assistant_message,
                metadata={
                    "status": "PENDING_REVIEW",
                    "card_id": card["card_id"],
                    "draft_id": pending_draft_id,
                    "audience_type": revised["audience_type"],
                    "resolution_meta": revised["resolution_meta"],
                },
            )
            # Auto-update session title if not custom (subject may have changed)
            session_summary = sessions.get_session_summary(session_id)
            session_title = None
            if session_summary and not session_summary.get("is_custom_title", False):
                new_title = build_email_session_title(card.get("to", []), card.get("subject", ""), request.user_message)
                sessions.update_session_title(session_id, new_title, is_custom=False)
                session_title = new_title
            elif session_summary:
                session_title = session_summary.get("title")

            return ChatTurnResponse(
                session_id=session_id,
                status="PENDING_REVIEW",
                assistant_message=assistant_message,
                parsed={"source": "draft_tweak"},
                resolutions={},
                draft_card=card,
                review_reason=review_reason,
                session_title=session_title,
            )

        # Contact registry (rebuild once from the corpus when empty).
        resolver = ContactResolver(acc_settings.contacts_path)
        try:
            if resolver.is_empty():
                resolver.rebuild_from_emails(store.load_cleaned_emails())
        except Exception:
            pass

        # Load recent conversation history for multi-turn context (last 8 messages)
        recent_messages = sessions.get_recent_messages(session_id, limit=8)

        parsed = _parse_chat_intent(
            acc_settings,
            request.user_message,
            resolver.contact_names(),
            _build_contact_gazetteer(resolver),
            conversation_history=recent_messages,
        )

        to_res = resolver.resolve_many(parsed["to_names"])
        cc_res = resolver.resolve_many(parsed["cc_names"])
        bcc_res = resolver.resolve_many(parsed["bcc_names"])
        resolution_lists = {"to": to_res, "cc": cc_res, "bcc": bcc_res}

        def _schema_resolution(resolution: Any) -> ContactResolution:
            matched = resolution.matched
            return ContactResolution(
                query=resolution.query,
                status=resolution.status,
                matched_email=matched.email if matched else None,
                matched_name=(matched.full_name or matched.email) if matched else None,
                candidates=[c.to_dict() for c in resolution.candidates],
                reason=resolution.reason,
            )

        def _schemas(lists: dict[str, list[Any]]) -> dict[str, list[ContactResolution]]:
            return {key: [_schema_resolution(r) for r in value] for key, value in lists.items()}

        # No recipient at all -> ask immediately.
        if not to_res:
            message = "I couldn't find a recipient. Who should I send this to?"
            sessions.append_message(session_id, "assistant", message, metadata={"status": "NEEDS_CLARIFICATION"})
            return ChatTurnResponse(
                session_id=session_id,
                status="NEEDS_CLARIFICATION",
                assistant_message=message,
                parsed=parsed,
                resolutions=_schemas(resolution_lists),
            )

        # Unknown or ambiguous names -> ask for clarification instead of guessing.
        unresolved = [r for r in (to_res + cc_res + bcc_res) if r.status != "MATCHED"]
        if unresolved:
            lines: list[str] = []
            # Determine which field the first unresolved name belongs to
            target_field = "to"
            first_unresolved = unresolved[0]
            if first_unresolved in cc_res:
                target_field = "cc"
            elif first_unresolved in bcc_res:
                target_field = "bcc"

            for resolution in unresolved:
                if resolution.candidates:
                    options = ", ".join(
                        f"{c.full_name or c.email} <{c.email}>" for c in resolution.candidates
                    )
                    lines.append(f"'{resolution.query}' is ambiguous - did you mean: {options}?")
                else:
                    lines.append(
                        f"I don't have a contact matching '{resolution.query}'. Please confirm their email address."
                    )
            message = "I need clarification before drafting:\n" + "\n".join(lines)
            sessions.append_message(session_id, "assistant", message, metadata={"status": "NEEDS_CLARIFICATION"})

            # Persist pending clarification payload
            pending_payload = {
                "action": parsed.get("action", "send"),
                "intent_bullets": parsed.get("intent_bullets", ""),
                "subject_hint": parsed.get("subject_hint", ""),
                "unresolved_names": [r.query for r in unresolved],
                "target_field": target_field,
                "to": [r.matched.email for r in to_res if r.matched],
                "cc": [r.matched.email for r in cc_res if r.matched],
                "bcc": [r.matched.email for r in bcc_res if r.matched],
            }
            sessions.set_pending_clarification(session_id, pending_payload)

            return ChatTurnResponse(
                session_id=session_id,
                status="NEEDS_CLARIFICATION",
                assistant_message=message,
                parsed=parsed,
                resolutions=_schemas(resolution_lists),
            )

        to_emails = [r.matched.email for r in to_res if r.matched]
        cc_emails = [r.matched.email for r in cc_res if r.matched]
        bcc_emails = [r.matched.email for r in bcc_res if r.matched]

        # Tier 4: first-recipient gate.
        review_reasons: list[str] = []
        for email in to_emails + cc_emails:
            recipient_profile = store.get_recipient_profile(email)
            if recipient_profile is None or recipient_profile.sent_count == 0:
                review_reasons.append(f"first contact with {email}")
        if not request.auto_send:
            review_reasons.append("auto_send is False (first-recipient gate)")

        profile = store.load_profile()
        # Deterministic audience/policy resolution runs once, before drafting.
        resolution_context = _build_resolution_context(
            acc_settings,
            _resolution_account_id(account, acc_settings),
            to_emails,
            cc_emails,
            bcc_emails,
            store,
            query_text=parsed["intent_bullets"],
            current_instructions=request.user_message,
        )
        audience_type = str(resolution_context["audience_type"])
        resolution_meta = dict(resolution_context["resolution_meta"])
        draft_source = "model"
        if profile is None:
            review_reasons.append("no style profile built yet")
            profile = _default_draft_profile()
        try:
            recipient_profiles = {}
            for email in to_emails + cc_emails:
                recipient_profile = store.get_recipient_profile(email)
                if recipient_profile:
                    recipient_profiles[email.lower()] = recipient_profile
            draft_body = QwenDrafter(acc_settings).generate_draft(
                profile=profile,
                cleaned_emails=store.load_cleaned_emails(),
                intent_bullets=parsed["intent_bullets"],
                recipient_email=to_emails[0] if to_emails else None,
                incoming_context=None,
                cc_recipients=cc_emails,
                bcc_recipients=bcc_emails,
                recipient_profiles=recipient_profiles,
                context=resolution_context,
                author_display_name=(account.display_name if account else ""),
            )
            if not draft_body or not draft_body.strip():
                raise DrafterUnavailable("The model returned an empty draft.")
        except DrafterUnavailable as exc:
            draft_source = "fallback_template"
            review_reasons.append(f"drafting model unavailable ({exc})")
            draft_body = _fallback_draft(profile, _resolve_primary_name(to_res), parsed["intent_bullets"])
        except Exception as exc:
            draft_source = "fallback_template"
            review_reasons.append(f"draft generation error ({exc})")
            draft_body = _fallback_draft(profile, _resolve_primary_name(to_res), parsed["intent_bullets"])

        subject = parsed.get("subject_hint") or ""
        if parsed["action"] == "reply" and subject and not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"

        will_send = request.auto_send and not review_reasons and bool(draft_body)
        status = "SENT" if will_send else "PENDING_REVIEW"
        if will_send:
            try:
                receipt: SendReceipt = _connector_for_account(acc_settings).send_email(
                    OutboundEmailRequest(
                        to=to_emails, cc=cc_emails, bcc=bcc_emails, subject=subject, body=draft_body or ""
                    )
                )
                if receipt.status == "sent":
                    for email in to_emails + cc_emails:
                        store.increment_recipient_sent_count(email)
                else:
                    status = "PENDING_REVIEW"
                    review_reasons.append(f"send failed: {receipt.error}")
            except Exception as exc:
                status = "PENDING_REVIEW"
                review_reasons.append(f"send error: {exc}")

        # Generate a draft_id for pending drafts so they can be approved later
        draft_id = str(uuid.uuid4()) if status == "PENDING_REVIEW" else None

        card = sessions.upsert_draft_card(
            session_id=session_id,
            to=to_emails,
            cc=cc_emails,
            bcc=bcc_emails,
            subject=subject,
            body=draft_body or "",
            status=status,
            draft_id=draft_id,
            audience_type=audience_type,
            resolution_meta=resolution_meta,
        )
        card["warnings"] = [
            {
                "id": f"review-{index}",
                "severity": "warning",
                "title": "Review required",
                "detail": reason,
            }
            for index, reason in enumerate(review_reasons)
        ]
        card["retrieved_examples"] = []
        card["model_used"] = acc_settings.model_name or ""
        card["review_reason"] = "; ".join(review_reasons)

        # If pending review, save to pending_drafts for approve-and-learn
        if draft_id is not None:
            import json
            recipient_profiles_data = {}
            for email in to_emails + cc_emails:
                rp = store.get_recipient_profile(email)
                if rp:
                    recipient_profiles_data[email.lower()] = rp.model_dump(mode="json")
            with transaction(acc_settings.sqlite_path) as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pending_drafts (
                        draft_id TEXT PRIMARY KEY,
                        profile_id TEXT NOT NULL,
                        request_json TEXT NOT NULL,
                        draft TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        recipient_profiles_json TEXT NOT NULL,
                        audience_type TEXT NOT NULL DEFAULT '1on1_private',
                        resolution_meta_json TEXT NOT NULL DEFAULT '{}'
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO pending_drafts (draft_id, profile_id, request_json, draft, created_at,
                                                recipient_profiles_json, audience_type, resolution_meta_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        draft_id,
                        profile.profile_id,
                        json.dumps({
                            "to": to_emails,
                            "cc": cc_emails,
                            "bcc": bcc_emails,
                            "subject": subject,
                            "intent_bullets": parsed["intent_bullets"],
                            "provider": account.provider,
                            "thread_id": None,
                            "in_reply_to": None,
                            "session_id": session_id,
                            "card_id": card["card_id"],
                            "audience_type": audience_type,
                            "resolution_meta": resolution_meta,
                        }),
                        draft_body,
                        datetime.now(timezone.utc).isoformat(),
                        json.dumps(recipient_profiles_data),
                        audience_type,
                        json.dumps(resolution_meta),
                    ),
                )

        if status == "SENT":
            store.record_pilot_event("draft_generated", audience_type=audience_type, draft_id=draft_id or card["card_id"])
            store.record_pilot_event("draft_sent", audience_type=audience_type, draft_id=draft_id or card["card_id"])
            assistant_message = f"Sent your email to {', '.join(to_emails)}."
        else:
            store.record_pilot_event("draft_generated", audience_type=audience_type, draft_id=draft_id or card["card_id"])
            assistant_message = (
                f"Drafted an email to {', '.join(to_emails)} and held it for review: "
                + "; ".join(review_reasons)
            )
        sessions.append_message(
            session_id,
            "assistant",
            assistant_message,
            metadata={
                "status": status,
                "card_id": card["card_id"],
                "draft_source": draft_source,
                "audience_type": audience_type,
                "resolution_meta": resolution_meta,
            },
        )

        # Auto-update session title if not custom
        session_summary = sessions.get_session_summary(session_id)
        session_title = None
        if session_summary and not session_summary.get("is_custom_title", False):
            new_title = build_email_session_title(to_emails, subject, request.user_message)
            sessions.update_session_title(session_id, new_title, is_custom=False)
            session_title = new_title
        elif session_summary:
            session_title = session_summary.get("title")

        return ChatTurnResponse(
            session_id=session_id,
            status=status,
            assistant_message=assistant_message,
            parsed=parsed,
            resolutions=_schemas(resolution_lists),
            draft_card=card,
            review_reason="; ".join(review_reasons) if review_reasons else None,
            session_title=session_title,
        )

    # Serve the compiled SPA without allowing StaticFiles to intercept unknown
    # client-side routes (for example /workspace after OAuth callback).
    frontend_root = runtime_settings.project_root
    if settings is not None:
        # Isolated source apps may supply a frontend beside their data directory.
        custom_root = runtime_settings.local_user_data_dir.parent
        if (custom_root / "frontend" / "dist").is_dir():
            frontend_root = custom_root
    frontend_dist = frontend_root / "frontend" / "dist"
    assets_dir = frontend_dist / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/favicon.svg", include_in_schema=False)
    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        icon = frontend_dist / "favicon.svg"
        if not icon.is_file():
            raise HTTPException(status_code=404, detail="Favicon not found.")
        return FileResponse(icon)

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str) -> FileResponse:
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        requested = frontend_dist / full_path
        if full_path and requested.is_file():
            return FileResponse(requested)
        index = frontend_dist / "index.html"
        if not index.is_file():
            raise HTTPException(status_code=404, detail="Frontend build not found.")
        return FileResponse(index, headers=SPA_NO_CACHE_HEADERS)

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.main:app", host="127.0.0.1", port=8000, reload=False)
