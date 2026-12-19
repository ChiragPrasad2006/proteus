"""Pydantic v2 schemas for local email extraction and style profiling."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

Formality = Literal["casual", "semi-formal", "strict-executive", "blunt-technical"]
Directness = Literal["low", "balanced", "high"]
VocabularyLevel = Literal["simple", "standard-professional", "advanced-technical"]
SentenceStructure = Literal["short & punchy", "detailed & analytical", "warm & conversational"]
AudienceMode = Literal["1on1_private", "group_cc", "broadcast_bcc"]
RelationshipTier = Literal["executive_or_client", "peer", "direct_report", "external", "unknown"]


class StrictModel(BaseModel):
    """Base model that rejects unintended client fields."""

    model_config = ConfigDict(extra="forbid")


class EmailMessage(StrictModel):
    """Normalized sent-email record independent of its source provider."""

    message_id: str
    recipient_email: str = ""
    recipient_domain: str = ""
    subject: str = ""
    raw_body: str
    timestamp: datetime | None = None
    thread_id: str = ""

    @field_validator("recipient_domain", mode="before")
    @classmethod
    def derive_domain(cls, value: str, info: Any) -> str:
        """Derive a recipient domain when a connector supplied only an address."""
        if value:
            return value.lower()
        recipient = str(info.data.get("recipient_email", ""))
        return recipient.rsplit("@", 1)[-1].lower() if "@" in recipient else ""


class RawSentEmail(EmailMessage):
    """Semantic alias for raw, uncleaned Sent-mail records."""


class CleanedSentEmail(EmailMessage):
    """Sent email with reply history removed and signature preserved separately."""

    clean_body: str
    signature: str = ""
    word_count: int = Field(ge=0)


class GreetingFrequency(StrictModel):
    pattern: str
    pct: float = Field(ge=0, le=100)


class StylometryMetrics(StrictModel):
    top_greetings: list[GreetingFrequency] = Field(default_factory=list)
    exact_signoff: str = ""
    avg_sentence_length_words: float = 0.0
    avg_email_length_words: float = 0.0
    avg_paragraph_count: float = 0.0
    exclamation_rate: float = 0.0
    emoji_rate: float = 0.0
    uses_bullet_lists_pct: float = 0.0


class GlobalStyleCard(StrictModel):
    """LLM-derived global traits using the fields required by Tier 1."""

    formality: Formality
    tone: str
    directness: Directness
    vocabulary_level: VocabularyLevel
    sentence_structure: SentenceStructure
    formatting_preferences: list[str] = Field(max_length=6)
    characteristic_phrases: list[str] = Field(max_length=5)
    source: Literal["ollama", "transformers", "llama_cpp", "heuristic"]
    model: str = ""
    sampled_email_count: int = Field(ge=0)


class CorpusStatistics(StrictModel):
    total_sent_emails: int = Field(ge=0)
    clean_emails_retained: int = Field(ge=0)
    top_recipients: list[dict[str, Any]] = Field(default_factory=list)


class RecipientProfile(StrictModel):
    """Per-recipient learned style profile stored in SQLite."""

    recipient_email: str
    recipient_domain: str
    relationship_tier: RelationshipTier = "unknown"
    preferred_greeting: str = ""
    sent_count: int = 0
    learned_rules_json: list[str] = Field(default_factory=list, max_length=2)
    last_updated: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


# A staged chat draft may precede calibration. Never persist this as a learned profile.
DEFAULT_DRAFT_PROFILE_ID = "uncalibrated-chat"


class UserStyleProfile(StrictModel):
    profile_id: str
    created_at: datetime
    deterministic_stylometry: StylometryMetrics
    global_style_card: GlobalStyleCard
    corpus_statistics: CorpusStatistics
    # Global learned rules (capped at 10 active atomic rules)
    global_learned_rules: list[str] = Field(default_factory=list, max_length=10)


class OnboardingRequest(StrictModel):
    provider: Literal["gmail", "outlook", "zoho", "imap", "mbox"]
    limit: int = Field(default=300, ge=1, le=500)
    credentials: dict[str, Any] = Field(default_factory=dict)
    file_path: str | None = None


class OnboardingStatus(StrictModel):
    provider: str
    extracted_emails: int = Field(ge=0)
    clean_emails_retained: int = Field(ge=0)
    dropped_emails: int = Field(ge=0)
    storage_path: str


class BuildProfileRequest(StrictModel):
    """Reserved for explicit future options; model selection remains local-only."""

    force_refresh: bool = False


class RetrievedExample(StrictModel):
    """A retrieved few-shot example for draft generation."""

    message_id: str
    recipient_email: str
    recipient_domain: str
    subject: str
    clean_body: str
    greeting: str
    signoff: str
    word_count: int
    timestamp: str
    # New fields for audience-aware retrieval
    audience_mode: AudienceMode = "1on1_private"
    cc_count: int = 0
    bcc_count: int = 0
    timestamp_epoch: float = 0.0


class RetrieveRequest(StrictModel):
    """Request for few-shot example retrieval."""

    query_text: str = ""
    recipient_email: str | None = None
    recipient_domain: str | None = None
    k: int = Field(default=2, ge=1, le=10)
    min_word_count: int = Field(default=25, ge=0)
    audience_mode: AudienceMode = "1on1_private"


class RetrieveResponse(StrictModel):
    """Response with retrieved few-shot examples."""

    examples: list[RetrievedExample] = Field(default_factory=list)
    total_indexed: int = 0


class DraftRequest(StrictModel):
    """Request for personalized draft generation."""

    intent_bullets: str
    recipient_email: str | None = None
    incoming_context: str | None = None
    model_name: str | None = None
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    current_instructions: str | None = None


class DraftResponse(StrictModel):
    """Response with generated email draft."""

    draft: str
    model_used: str
    retrieved_examples: list[RetrievedExample] = Field(default_factory=list)
    profile_id: str
    audience_type: AudienceMode = "1on1_private"
    resolution_meta: dict[str, Any] = Field(default_factory=dict)


class ReindexRequest(StrictModel):
    """Request to reindex the vector store."""

    force: bool = False


class ReindexResponse(StrictModel):
    """Response after reindexing."""

    indexed_count: int
    table_name: str


# Tier 1 Upgrade: Outbound email schemas
class OutboundEmailRequest(StrictModel):
    """Request to send an email via a provider."""

    to: list[str] = Field(min_length=1)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str
    body: str
    attachments: list[str] = Field(default_factory=list)
    thread_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)


class SendReceipt(StrictModel):
    """Receipt returned after sending an email."""

    message_id: str
    thread_id: str | None = None
    status: Literal["sent", "failed"]
    error: str | None = None


# Tier 4: Automation & Self-Improving Dispatch
class DispatchRequest(StrictModel):
    """Request for autonomous email dispatch with first-recipient gate."""

    provider: Literal["gmail", "outlook", "zoho", "imap", "demo"]
    to: list[str] = Field(min_length=1)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str
    intent_bullets: str
    incoming_email_context: str | None = None
    thread_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)
    attachments: list[str] = Field(default_factory=list)
    auto_send: bool = False


class DispatchResponse(StrictModel):
    """Response from autonomous dispatch."""

    draft_id: str
    status: Literal["SENT", "PENDING_REVIEW"]
    review_reason: str | None = None
    draft: str | None = None
    receipt: SendReceipt | None = None


class ApproveAndLearnRequest(StrictModel):
    """Request to approve a pending draft and extract style rules from user edits."""

    _checked_envelope: dict[str, Any] | None = PrivateAttr(default=None)
    draft_id: str
    final_subject: str
    final_body: str
    relationship_tier_override: RelationshipTier | None = None


class ApproveAndLearnResponse(StrictModel):
    """Response after approving and learning from user edits."""

    status: Literal["SENT", "FAILED"]
    receipt: SendReceipt | None = None
    extracted_rules: list[str] = Field(default_factory=list)
    rule_scope: Literal["recipient", "global"] = "global"


# Imports needed for the new types
from datetime import timezone


# --- Multi-account, OAuth2 connect, contacts, and chat session schemas ---
class GoogleAuthStartResponse(StrictModel):
    """Authorization URL + state for the Google OAuth2 desktop flow."""

    auth_url: str
    state: str
    redirect_uri: str


class GoogleOAuthCredentialsUpload(StrictModel):
    """Upload Google OAuth client_secret.json content."""

    client_secret_json: str  # JSON content of client_secret.json


class GoogleOAuthCredentialsStatus(StrictModel):
    """Status of Google OAuth credentials."""

    configured: bool
    message: str


class IdentityLoginRequest(StrictModel):
    """Local identity fallback when an OAuth client is not configured."""

    email: str = Field(min_length=3, max_length=320)
    display_name: str = Field(min_length=1, max_length=120)
    provider: Literal["gmail", "outlook", "zoho"] = "gmail"


class ConnectAppPasswordRequest(StrictModel):
    """One Gmail App Password used only for local IMAP/SMTP verification."""

    app_password: str = Field(min_length=16, max_length=32)
    limit: int = Field(default=300, ge=1, le=500)


class MailboxConnectResponse(StrictModel):
    """Mailbox setup completion summary; never includes credentials."""

    account: dict[str, Any]
    extracted_emails: int
    clean_emails_retained: int
    message: str


class InitialSyncStatusResponse(StrictModel):
    """Account-scoped first-launch mailbox knowledge sync status."""

    initial_sync_completed: bool = False
    running: bool = False
    stage: str = "idle"
    sent_processed: int = 0
    sent_total: int = 0
    personas_built: int = 0
    inbox_threads_indexed: int = 0
    last_synced_at: str = ""
    error: str = ""


class AccountSwitchRequest(StrictModel):
    """Switch the active account."""

    account_id: str


class AccountListResponse(StrictModel):
    """All connected accounts plus the currently active one."""

    accounts: list[dict[str, Any]] = Field(default_factory=list)
    active_account_id: str | None = None


class ContactResolution(StrictModel):
    """Resolution of one free-text recipient name against the contacts registry."""

    query: str
    status: Literal["MATCHED", "NEEDS_CLARIFICATION"]
    matched_email: str | None = None
    matched_name: str | None = None
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    reason: str = ""


class DraftTweakRequest(StrictModel):
    """Revision of a staged draft without reparsing its recipient intent."""

    draft_id: str
    tweak_instruction: str = Field(min_length=1)
    current_to: list[str] | None = None
    current_cc: list[str] | None = None
    current_bcc: list[str] | None = None
    current_subject: str | None = None
    current_body: str | None = None


class DraftTweakResponse(StrictModel):
    draft_id: str
    subject: str
    body: str
    audience_type: AudienceMode = "1on1_private"
    resolution_meta: dict[str, Any] = Field(default_factory=dict)


class ChatTurnRequest(StrictModel):
    """One natural-language turn in a chat session."""

    account_id: str | None = None
    session_id: str | None = None
    user_message: str = Field(min_length=1)
    auto_send: bool = False


class ChatTurnResponse(StrictModel):
    """Result of parsing, resolving, drafting, and gating a chat turn."""

    session_id: str
    status: Literal["DRAFTED", "PENDING_REVIEW", "SENT", "NEEDS_CLARIFICATION", "ERROR"]
    assistant_message: str
    parsed: dict[str, Any] = Field(default_factory=dict)
    resolutions: dict[str, list[ContactResolution]] = Field(default_factory=dict)
    draft_card: dict[str, Any] | None = None
    review_reason: str | None = None
    session_title: str | None = None


class ChatSessionSummary(StrictModel):
    """Lightweight chat session row."""

    session_id: str
    account_id: str
    title: str = ""
    created_at: str
    updated_at: str
    message_count: int = 0
    pending_clarification: dict[str, Any] = {}
    is_custom_title: bool = False
    pinned: bool = False


class SessionPinRequest(StrictModel):
    """Toggle the pinned flag of a chat session (per account)."""

    pinned: bool = False


class ProfileRuleUpdateRequest(StrictModel):
    """Replace the text of a learned style rule."""

    text: str = Field(min_length=1)


class ProfileRuleResponse(StrictModel):
    rule_id: str
    text: str


class ProfileRuleForgetResponse(StrictModel):
    forgotten: bool = True
    rule_id: str


class ProfileRecipientRulesResponse(StrictModel):
    rules: list[dict[str, str]] = Field(default_factory=list)


class DraftUpdateRequest(StrictModel):
    """Editable fields of a staged draft (Save draft)."""

    to: list[str] | None = None
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = None
    body: str | None = None


class DraftUpdateResponse(StrictModel):
    draft_id: str
    updated_at: str
    audience_type: AudienceMode = "1on1_private"
    resolution_meta: dict[str, Any] = Field(default_factory=dict)


class DraftDeleteResponse(StrictModel):
    deleted: bool = True
    draft_id: str


class StagedDraftDetailResponse(StrictModel):
    """A pending draft loaded directly by id (for /workspace?draft_id=<id>)."""

    draft_id: str
    status: str = "PENDING_REVIEW"
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = ""
    body: str = ""
    audience_type: AudienceMode = "1on1_private"
    resolution_meta: dict[str, Any] = Field(default_factory=dict)
    model_used: str = ""
    review_reason: str = ""


class McpSettingsResponse(StrictModel):
    """Account-scoped MCP send policy and Black Box flag."""

    send_policy: Literal["stage_only", "approved_contacts", "full_auto"] = "stage_only"
    black_box_mode: bool = False
    updated_at: str = ""


class McpSettingsUpdateRequest(StrictModel):
    """Partial update for MCP settings; unknown fields are rejected."""

    send_policy: Literal["stage_only", "approved_contacts", "full_auto"] | None = None
    black_box_mode: bool | None = None


class McpAuditEntry(StrictModel):
    """One content-free MCP audit row."""

    id: int
    timestamp: str
    tool_name: str
    draft_id: str = ""
    action: str = ""
    outcome: str
    audience_type: str = "1on1_private"
    recipient_count: int = 0
    privacy_mode: str = "standard"


class McpAuditListResponse(StrictModel):
    entries: list[McpAuditEntry] = Field(default_factory=list)
    count: int = 0


class ChatSessionListResponse(StrictModel):
    sessions: list[ChatSessionSummary] = Field(default_factory=list)


class ChatSessionCreateRequest(StrictModel):
    title: str = ""


class ChatSessionRenameRequest(StrictModel):
    title: str = Field(min_length=1, max_length=100)


class ChatSessionDetailResponse(StrictModel):
    session: dict[str, Any]
    messages: list[dict[str, Any]] = Field(default_factory=list)
    draft_cards: list[dict[str, Any]] = Field(default_factory=list)


# --- Read-only Inbox Threads & Manual Reply Drafting ---
class InboxThreadSummary(StrictModel):
    thread_id: str
    subject: str = ""
    snippet: str = ""
    last_message_at: str = ""
    message_count: int = 0
    participants: list[str] = Field(default_factory=list)
    unread: bool = False
    latest_sender_name: str = ""
    latest_sender_email: str = ""


class InboxThreadListResponse(StrictModel):
    threads: list[InboxThreadSummary] = Field(default_factory=list)


class InboxThreadMessage(StrictModel):
    message_id: str
    from_name: str = ""
    from_email: str = ""
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    date: str = ""
    subject: str = ""
    body_text: str = ""
    in_reply_to: str = ""
    references: list[str] = Field(default_factory=list)


class InboxThreadDetailResponse(StrictModel):
    thread_id: str
    subject: str = ""
    participants: list[str] = Field(default_factory=list)
    messages: list[InboxThreadMessage] = Field(default_factory=list)


class DraftReplyRequest(StrictModel):
    reply_mode: Literal["reply", "reply_all"] = "reply"
    instruction: str | None = None


class DraftReplyResponse(StrictModel):
    draft_id: str
    id: str
    status: Literal["PENDING_REVIEW"] = "PENDING_REVIEW"
    to: list[str]
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str
    body: str
    thread_id: str
    in_reply_to: str = ""
    references: list[str] = Field(default_factory=list)
    audience_type: AudienceMode = "1on1_private"
    resolution_meta: dict[str, Any] = Field(default_factory=dict)
    retrieved_examples: list[RetrievedExample] = Field(default_factory=list)
    model_used: str = ""
    review_reason: str = ""
    warnings: list[dict[str, Any]] = Field(default_factory=list)


# --- Pre-send Explainability & Local-Only Pilot Metrics ---
class SuppressedRuleExplainability(StrictModel):
    rule: str
    reason: str


class ExplainabilityPayload(StrictModel):
    audience_type: AudienceMode
    audience_label: Literal["1:1 Private", "Group CC", "Broadcast BCC"]
    audience_reason: str
    confidence_level: Literal["high", "medium", "low"]
    retrieved_examples_count: int = Field(ge=0)
    retrieved_examples_summary: str
    recipient_rules_used: list[str] = Field(default_factory=list)
    global_rules_used: list[str] = Field(default_factory=list)
    suppressed_rules: list[SuppressedRuleExplainability] = Field(default_factory=list)
    default_style_used: bool = False
    default_style_reason: str | None = None


class PilotMetricsResponse(StrictModel):
    """Strictly local, account-scoped aggregate counts with zero email content or PII."""

    total_drafts_generated: int = Field(default=0, ge=0)
    inbox_replies_drafted: int = Field(default=0, ge=0)
    drafts_refined: int = Field(default=0, ge=0)
    drafts_sent: int = Field(default=0, ge=0)
    drafts_discarded: int = Field(default=0, ge=0)
    active_days: int = Field(default=0, ge=0)
    active_dates: list[str] = Field(default_factory=list)
    learned_rules_count: int = Field(default=0, ge=0)
    audience_breakdown: dict[AudienceMode, int] = Field(
        default_factory=lambda: {
            "1on1_private": 0,
            "group_cc": 0,
            "broadcast_bcc": 0,
        }
    )


# --- Outlook (Microsoft Graph OAuth2) & Zoho Mail schemas ---
ZohoRegion = Literal["in", "com", "eu", "com.au", "jp"]


class OutlookOAuthConfigureRequest(StrictModel):
    client_id: str = Field(min_length=4, max_length=256)
    client_secret: str = Field(default="", max_length=512)
    tenant_id: str = Field(default="common", min_length=1, max_length=128)


class OutlookOAuthStatusResponse(StrictModel):
    configured: bool
    tenant_id: str = "common"
    has_client_secret: bool = False
    redirect_uri: str
    message: str


class OutlookAuthStartResponse(StrictModel):
    auth_url: str
    state: str
    redirect_uri: str


class ConnectZohoRequest(StrictModel):
    email: str = Field(min_length=3, max_length=320)
    display_name: str | None = Field(default=None, max_length=120)
    app_password: str = Field(min_length=4, max_length=128)
    region: ZohoRegion = "in"
    limit: int = Field(default=200, ge=1, le=500)


class ZohoOAuthConfigureRequest(StrictModel):
    client_id: str = Field(min_length=4, max_length=256)
    client_secret: str = Field(min_length=4, max_length=512)
    region: ZohoRegion = "in"


class ZohoOAuthStatusResponse(StrictModel):
    configured: bool
    region: ZohoRegion = "in"
    redirect_uri: str
    message: str


class ZohoAuthStartResponse(StrictModel):
    auth_url: str
    state: str
    redirect_uri: str
