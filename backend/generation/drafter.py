"""Personalized email draft generation using fine-tuned Qwen3-8B with audience topology prompting."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

from backend.config import Settings
from backend.retrieval import LanceDBVectorStore, LocalEmbedder
from backend.schemas import (
    CleanedSentEmail,
    GlobalStyleCard,
    RecipientProfile,
    UserStyleProfile,
    AudienceMode,
    RelationshipTier,
)


class DrafterUnavailable(RuntimeError):
    """No permitted local inference runtime could generate a draft."""


class QwenDrafter:
    """Generate personalized email drafts using local Qwen3-8B model with audience topology."""

    SYSTEM_PROMPT_TEMPLATE = """You are a personalized email writer. Adopt the persona and style profile provided in the prompt, write concise, high-impact emails, and avoid corporate AI clichés (such as 'I hope this email finds you well', 'delve', 'tapestry', 'furthermore').

Tier 1 factual grounding (highest priority): include EVERY concrete fact, metric, date, entity name, and exact KEY=VALUE or identifier from the user's request and incoming context verbatim (keep KEY=VALUE tokens intact; never rewrite them as prose). Never invent timelines, deadlines, commitments, or constraints not present in the request, and never let characteristic style phrases displace requested facts.

Write plain-text human emails ONLY. Never use Markdown formatting (**bold**, *italics*, ### headings, code blocks).

Write flowing, conversational paragraphs the way a person would actually type the email. NEVER write report, ticket, or memo headings and NEVER write field labels such as "Project Deadline", "Severity Score", "SLA allowed hours", "Request", "Confirmation", "Outstanding Issues", "Action Items", "Summary", "Priority", "Status" or "Next Steps". Put that information into ordinary sentences instead.

Use the reference emails ONLY to match tone, cadence, greeting, and sign-off. NEVER copy facts, metrics, severity scores, SLA hours, or unrelated details from reference emails or templates."""

    _CLOSING_PHRASE_PATTERN = (
        r"(?:kind\s+regards|warm\s+regards|best\s+regards|all\s+the\s+best|"
        r"many\s+thanks|thanks\s+again|thank\s+you|talk\s+soon|take\s+care|"
        r"best\s+wishes|yours\s+sincerely|yours\s+truly|with\s+gratitude|"
        r"regards|best|thanks|cheers|sincerely|respectfully|warmly|cordially)"
    )
    _STANDALONE_CLOSING_RE = re.compile(
        rf"^\s*{_CLOSING_PHRASE_PATTERN}\s*[,!]?\s*$",
        re.IGNORECASE,
    )
    _INLINE_CLOSING_RE = re.compile(
        rf"^\s*{_CLOSING_PHRASE_PATTERN}\s*(?:,|-|—)\s*(?P<name>[A-Za-z][A-Za-z\s.'-]{{0,39}})$",
        re.IGNORECASE,
    )

    #: Report/ticket labels that must never survive as headings in a drafted email.
    REPORT_HEADING_LABELS = {
        "project deadline", "deadline", "severity score", "severity", "sla allowed hours",
        "sla", "outstanding issues", "outstanding issue", "action items", "action item",
        "next steps", "impact", "resolution", "category", "priority", "timeline",
        "assigned to", "reported by", "reference id", "ticket id", "issue date",
        "request", "confirmation", "summary", "status", "subject", "re",
    }

    #: Labels whose value reads better as a plain sentence than as "The X is Y".
    REPORT_HEADING_VALUE_ONLY_LABELS = {
        "request", "confirmation", "summary", "status", "subject", "re", "issue date",
    }

    #: Labels whose *standalone* form is a report artefact and is dropped.
    #: Ambiguous words (subject, status, summary, request, …) are only rewritten
    #: when they carry a value, so plain headings keep their text.
    REPORT_HEADING_DROP_IF_BARE = {
        "project deadline", "deadline", "severity score", "severity", "sla allowed hours",
        "sla", "outstanding issues", "outstanding issue", "action items", "action item",
        "next steps", "impact", "resolution", "category", "priority", "timeline",
        "assigned to", "reported by", "reference id", "ticket id",
    }

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.embedder = LocalEmbedder()
        self.vector_store = LanceDBVectorStore(settings)

    def availability(self) -> dict[str, Any]:
        """Report local inference availability."""
        ollama_models = []
        ollama_error = ""
        try:
            response = httpx.get(f"{self.settings.ollama_url.rstrip('/')}/api/tags", timeout=5.0)
            response.raise_for_status()
            ollama_models = [item.get("name", "") for item in response.json().get("models", [])]
        except Exception as exc:
            ollama_error = str(exc)

        exported_hf = (self.settings.exported_model_dir / "config.json").is_file()
        active_model = next(
            (m for m in self.settings.ollama_models if m in ollama_models),
            self.settings.model_name,
        )
        return {
            "ollama_url": self.settings.ollama_url,
            "ollama_available_models": ollama_models,
            "preferred_ollama_model_available": any(
                m in ollama_models for m in self.settings.ollama_models
            ),
            "model": active_model,
            "ollama_error": ollama_error,
            "exported_transformers_model_available": exported_hf,
            "profiler_mode": self.settings.profiler_mode,
        }

    def _resolve_first_name(self, recipient_email: str, recipient_profiles: dict[str, RecipientProfile] | None) -> str:
        """Resolve the recipient's first name from profile or derive from email local-part.
        
        Returns a clean first name if clearly alphabetic; empty string if unknown (like kamisama7892@gmail.com).
        """
        if not recipient_email:
            return ""
        
        # Try to get from recipient profile first
        if recipient_profiles:
            profile = recipient_profiles.get(recipient_email.lower())
            if profile and profile.preferred_greeting:
                # Extract name from preferred greeting like "Hi Jatin," or "Hello Jatin"
                match = re.search(r"(?:hi|hello|dear)\s+([A-Za-z]+)", profile.preferred_greeting, re.IGNORECASE)
                if match:
                    return match.group(1).strip()
        
        # Derive from email local-part, but only if clearly alphabetic
        local = recipient_email.split("@")[0] if "@" in recipient_email else recipient_email
        # Split on common separators and take the first token
        for separator in (".", "_", "-", "+"):
            local = local.split(separator)[0]
        
        # Only return if it looks like a real name (alphabetic, reasonable length)
        if local.isalpha() and 2 <= len(local) <= 20:
            return local.capitalize()
        
        return ""

    def _format_style_profile(
        self,
        profile: UserStyleProfile,
        context: dict[str, Any] | None = None,
    ) -> str:
        """Format the user's style profile for the system prompt."""
        det = profile.deterministic_stylometry
        gsc = profile.global_style_card

        parts = [
            f"Formality: {gsc.formality}",
            f"Tone: {gsc.tone}",
            f"Directness: {gsc.directness}",
            f"Vocabulary Level: {gsc.vocabulary_level}",
            f"Sentence Structure: {gsc.sentence_structure}",
        ]

        if gsc.formatting_preferences:
            parts.append("Formatting Preferences: " + "; ".join(gsc.formatting_preferences))
        if gsc.characteristic_phrases:
            parts.append("Characteristic Phrases: " + ", ".join(gsc.characteristic_phrases))

        resolved_signoff = str((context or {}).get("signoff") or "").strip()
        effective_signoff = resolved_signoff or det.exact_signoff
        if effective_signoff:
            parts.append(f"Exact Sign-off: {effective_signoff}")
        if det.top_greetings:
            top_greeting = det.top_greetings[0].pattern
            parts.append(f"Primary Greeting: {top_greeting}")

        # Global learned rules (omit rules suppressed by deterministic policy)
        suppressed = {str(r).strip() for r in ((context or {}).get("suppressed_rules") or [])}
        active_global_rules = [
            rule for rule in profile.global_learned_rules if str(rule).strip() not in suppressed
        ]
        if active_global_rules:
            parts.append("Global Learned Rules: " + "; ".join(active_global_rules))

        return "\n".join(parts)

    def _format_recipient_profile(self, profile: RecipientProfile | None, recipient_email: str) -> str:
        """Format recipient-specific profile for the audience topology section."""
        if not profile:
            return f"Recipient: {recipient_email} (no prior history - first contact)"

        parts = [
            f"Recipient: {recipient_email}",
            f"Relationship Tier: {profile.relationship_tier}",
            f"Prior Emails Sent: {profile.sent_count}",
        ]
        if profile.preferred_greeting:
            parts.append(f"Preferred Greeting: {profile.preferred_greeting}")
        if profile.learned_rules_json:
            parts.append("Recipient-Specific Learned Rules: " + "; ".join(profile.learned_rules_json))
        return "\n".join(parts)

    def _resolve_author_display_name(
        self, profile: UserStyleProfile, author_display_name: str | None = None
    ) -> str:
        """Resolve the author's display name.

        Prefers the account display name supplied by the caller, then falls back
        to the persona's exact sign-off, which is where the profile records who
        the user writes as ("Best,\\nAlex" -> "Alex").
        """
        explicit = (author_display_name or "").strip()
        if explicit:
            return explicit
        signoff = str(profile.deterministic_stylometry.exact_signoff or "").strip()
        if not signoff:
            return ""
        return signoff.splitlines()[-1].strip()

    def _format_role_assignment(
        self,
        to_recipients: list[str],
        cc_recipients: list[str],
        bcc_recipients: list[str],
        recipient_first_name: str = "",
        author_display_name: str | None = None,
    ) -> str:
        """Build an unambiguous AUTHOR / RECIPIENT / CC-BCC role block.

        The author is the person writing the email; the recipient is the person
        being addressed. Mixing these two up produces greetings that address the
        sender themselves, so they are labelled explicitly and separately.
        """
        author = (author_display_name or "").strip() or "the sender"
        primary_to = to_recipients[0] if to_recipients else ""
        recipient_label = (
            f"{recipient_first_name} ({primary_to})" if recipient_first_name else primary_to
        )

        lines = ["=== ROLES (do not confuse these) ==="]
        lines.append(
            f"AUTHOR / SENDER (YOU): {author}\n"
            "  You write the email AS this person and sign off as this name. "
            "NEVER address the email to this name."
        )
        lines.append(
            f"PRIMARY RECIPIENT (ADDRESS THIS PERSON): {recipient_label or '(none specified)'}\n"
            "  Greet and address this person. Never greet yourself."
        )

        participants: list[str] = []
        for cc in cc_recipients:
            participants.append(f"  - Cc: {cc}")
        for bcc in bcc_recipients:
            participants.append(f"  - Bcc: {bcc}")
        if participants:
            lines.append("CC / BCC PARTICIPANTS (also read this email):")
            lines.extend(participants)
        else:
            lines.append("CC / BCC PARTICIPANTS: None")

        return "\n".join(lines)

    def _format_audience_topology(
        self,
        to_recipients: list[str],
        cc_recipients: list[str],
        bcc_recipients: list[str],
        profile: UserStyleProfile,
    ) -> str:
        """Build the Audience Topology section for the system prompt."""
        parts = ["=== AUDIENCE TOPOLOGY ==="]

        # Primary Addressee (To)
        primary_to = to_recipients[0] if to_recipients else ""
        recipient_profile = None
        if primary_to:
            # Try to load recipient profile from storage
            pass  # Will be filled in by generate_draft

        parts.append(f"Primary Addressee (To): {primary_to}")
        if recipient_profile:
            parts.append(self._format_recipient_profile(recipient_profile, primary_to))

        # Visible Observers (Cc)
        if cc_recipients:
            parts.append(f"\nVisible Observers (Cc): {len(cc_recipients)} recipient(s)")
            for cc in cc_recipients:
                parts.append(f"  - {cc}")
            parts.append(
                "INSTRUCTION: Visible CC recipients are present\u2014write for a shared multi-stakeholder audience "
                "rather than a private 1-on-1 exchange; keep context self-contained and avoid private shorthand."
            )
        else:
            parts.append("\nVisible Observers (Cc): None")

        # Hidden Recipients (Bcc)
        if bcc_recipients:
            parts.append(f"\nHidden Recipients (Bcc): {len(bcc_recipients)} recipient(s) - addresses hidden from To/Cc")
            parts.append(
                "INSTRUCTION: BCC recipients are hidden from To/CC\u2014do not address or mention them in the email body."
            )
        else:
            parts.append("\nHidden Recipients (Bcc): None")

        return "\n".join(parts)

    def _format_reference_examples(self, examples: list[dict[str, Any]]) -> str:
        """Format retrieved few-shot examples for the prompt as STYLE-ONLY examples."""
        if not examples:
            return "No reference examples available."

        formatted = []
        for i, ex in enumerate(examples[:3], 1):
            greeting = ex.get("greeting", "")
            signoff = ex.get("signoff", "")
            body = ex.get("clean_body", "")
            subject = ex.get("subject", "")
            audience_mode = ex.get("audience_mode", "1on1_private")
            formatted.append(
                f"=== STYLE-ONLY EXAMPLE {i} (to {ex.get('recipient_email', 'unknown')} [{audience_mode}]) ===\n"
                f"Subject: {subject}\n"
                f"Body: {body}\n"
                f"Greeting: {greeting}\n"
                f"Sign-off: {signoff}\n"
                f"[USE THIS EXAMPLE ONLY FOR TONE, GREETING STYLE, AND SIGN-OFF PATTERN. DO NOT COPY FACTS, METRICS, OR CONTENT.]"
            )
        return "\n\n".join(formatted)

    def _format_resolution_context(self, context: dict[str, Any] | None) -> str:
        """Render a deterministic resolution payload as authoritative prompt text."""
        if not context:
            return ""
        lines = [
            "=== DETERMINISTIC PERSONALIZATION POLICY (AUTHORITATIVE) ===",
            f"Audience type: {context.get('audience_type', '1on1_private')}",
        ]
        greeting = str(context.get("greeting") or "").strip()
        signoff = str(context.get("signoff") or "").strip()
        if greeting:
            lines.append(f"Greeting to use: {greeting}")
        if signoff:
            lines.append(f"Sign-off to use: {signoff}")
        lines.append(f"Target sentence length: {context.get('target_sentence_length', 16)} words")
        sections = [
            ("Policy directives (apply in order):", context.get("policy_directives") or []),
            ("Active rules (highest priority first):", context.get("applied_rules") or []),
        ]
        # A calm fallback deliberately omits the suppressed-rule listing: naming
        # the banned phrasings back to the model invites it to echo them.
        if not context.get("suppress_rule_listing"):
            sections.append(("Suppressed rules (DO NOT use):", context.get("suppressed_rules") or []))
        for title, entries in sections:
            if entries:
                lines.append(title)
                lines.extend(f"  - {entry}" for entry in entries)
        if context.get("cold_start_fallback"):
            lines.append(
                "Cold-start fallback: use the formal global style card and a clean "
                "professional baseline. Do NOT imitate casual 1:1 examples, and do NOT "
                "drop requested facts/metrics/KEY=VALUE tokens, invent timelines or "
                "commitments, or let style catchphrases displace requested facts."
            )
        return "\n".join(lines)

    def _build_system_prompt(
        self,
        profile: UserStyleProfile,
        examples: list[dict[str, Any]],
        to_recipients: list[str],
        cc_recipients: list[str],
        bcc_recipients: list[str],
        recipient_profiles: dict[str, RecipientProfile] | None = None,
        first_name: str = "",
        context: dict[str, Any] | None = None,
        author_display_name: str | None = None,
    ) -> str:
        """Build the complete system prompt with style profile, audience topology, and reference examples."""
        style_text = self._format_style_profile(profile, context=context)

        # Build recipient profiles dict for audience topology
        if recipient_profiles is None:
            recipient_profiles = {}

        audience_topology = self._format_audience_topology(to_recipients, cc_recipients, bcc_recipients, profile)
        examples_text = self._format_reference_examples(examples)

        # Resolve greeting with first_name. A resolved context greeting always
        # wins over the corpus-derived greeting (deterministic policy layer).
        greeting_instruction = ""
        resolved_greeting = str((context or {}).get("greeting") or "").strip()
        if resolved_greeting:
            greeting_instruction = f"\nPRIMARY GREETING TO USE: {resolved_greeting}"
        elif profile.deterministic_stylometry.top_greetings:
            top_greeting = profile.deterministic_stylometry.top_greetings[0].pattern
            if "{first_name}" in top_greeting:
                derived = top_greeting.replace("{first_name}", first_name) if first_name else top_greeting.replace("{first_name}", "").strip()
                derived = re.sub(r"\s+", " ", derived).strip()
                derived = re.sub(r",\s*,", ",", derived)
                greeting_instruction = f"\nPRIMARY GREETING TO USE: {derived}"
            else:
                greeting_instruction = f"\nPRIMARY GREETING TO USE: {top_greeting}"

        resolution_text = self._format_resolution_context(context)
        role_text = self._format_role_assignment(
            to_recipients,
            cc_recipients,
            bcc_recipients,
            recipient_first_name=first_name,
            author_display_name=self._resolve_author_display_name(profile, author_display_name),
        )
        prefix = (
            f"{self.SYSTEM_PROMPT_TEMPLATE}\n\n"
            f"{role_text}\n\n"
            f"=== USER STYLE PROFILE ===\n{style_text}\n\n"
            f"{audience_topology}\n\n"
        )
        if resolution_text:
            prefix += f"{resolution_text}\n\n"
        return prefix + (
            f"=== REFERENCE EXAMPLES FROM USER'S PAST SENT EMAILS (STYLE ONLY) ===\n{examples_text}"
            f"{greeting_instruction}"
        )

    def _build_user_prompt(
        self,
        intent_bullets: str,
        incoming_context: str | None = None,
    ) -> str:
        """Build the user prompt with optional incoming context and intent bullets."""
        parts = []
        if incoming_context:
            parts.append(f"Incoming Email Context:\n{incoming_context}\n")
        parts.append("Draft an email covering these points:\n" + intent_bullets)
        return "\n".join(parts)

    def _repair_json(self, content: str) -> str:
        """Remove markdown fences and extract the email draft."""
        cleaned = re.sub(r"^```(?:json)?\s*", "", content.strip(), flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.IGNORECASE)

        try:
            data = json.loads(cleaned)
            if isinstance(data, dict):
                for field in ("email", "draft", "email_output", "chosen_email", "body"):
                    if field in data and data[field]:
                        return str(data[field])
        except json.JSONDecodeError:
            pass

        return cleaned.strip()

    def _strip_report_headings(self, draft: str) -> str:
        """Rewrite report/ticket label lines as plain conversational sentences.

        ``Project Deadline: Monday`` becomes ``The project deadline is Monday.`` and a
        bare ``Request``/``Outstanding Issues`` heading is dropped; ordinary prose is
        left untouched.
        """
        lines = draft.split("\n")
        rewritten: list[str] = []
        for index, raw_line in enumerate(lines):
            stripped = raw_line.strip()
            if not stripped:
                rewritten.append(raw_line)
                continue
            candidate = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", stripped).strip()
            candidate = candidate.replace("**", "").strip()
            if not candidate:
                rewritten.append(raw_line)
                continue
            match = re.match(r"^(?P<label>[A-Za-z][A-Za-z0-9 /&]{1,40}?)\s*:\s*(?P<value>.+)$", candidate)
            if match:
                label = match.group("label").strip().lower()
                value = match.group("value").strip()
                if label in self.REPORT_HEADING_LABELS:
                    if not value:
                        continue  # label-only heading -> drop it
                    if label in self.REPORT_HEADING_VALUE_ONLY_LABELS:
                        sentence = value if value.endswith((".", "!", "?")) else f"{value}."
                    else:
                        sentence = f"The {label} is {value}"
                        sentence = sentence if sentence.endswith((".", "!", "?")) else f"{sentence}."
                    rewritten.append(sentence[0].upper() + sentence[1:])
                    continue
            bare = candidate.lower().rstrip(":")
            if len(candidate) <= 40 and bare in self.REPORT_HEADING_DROP_IF_BARE:
                continue  # standalone report heading -> drop it
            # An ambiguous label ("Request", "Summary", …) is only a heading when it
            # introduces a list; "Subject" over prose stays as prose.
            if len(candidate) <= 40 and bare in self.REPORT_HEADING_VALUE_ONLY_LABELS:
                following = ""
                for lookahead in lines[index + 1:]:
                    if lookahead.strip():
                        following = lookahead.strip()
                        break
                if following.startswith(("-", "*", "•")) or re.match(r"^\d+[.)]\s", following):
                    continue  # label introducing a list -> drop it
            rewritten.append(raw_line)
        return "\n".join(rewritten)

    #: Matches a leading salutation that addresses someone by name.
    _SALUTATION_RE = re.compile(
        r"^\s*(?:(?:hi|hello|hey|dear)\s+)?(?P<name>[A-Za-z][A-Za-z'’-]*)"
        r"\s*(?P<sep>[:,.\-—]\s*|,\s*)?(?P<rest>.*)$",
        re.IGNORECASE,
    )

    def _repair_sender_salutation(
        self,
        draft: str,
        greeting: str | None,
        sender_first_name: str,
        recipient_first_name: str,
    ) -> str:
        """Replace a greeting that addresses the sender with the resolved greeting.

        The model sometimes greets the author ("Hi Alex, ...") instead of the
        recipient. When the sender and recipient have different first names, the
        opening line is rewritten to the resolved recipient greeting.
        """
        if not greeting or not sender_first_name or not recipient_first_name:
            return draft
        if sender_first_name.strip().lower() == recipient_first_name.strip().lower():
            return draft

        lines = draft.splitlines()
        first_index = next((i for i, line in enumerate(lines) if line.strip()), None)
        if first_index is None:
            return draft

        match = self._SALUTATION_RE.match(lines[first_index])
        if not match:
            return draft
        addressed = match.group("name").strip().lower()
        if addressed != sender_first_name.strip().lower():
            return draft

        remainder = match.group("rest").strip()
        replacement = greeting.strip()
        if remainder:
            replacement = f"{replacement}\n\n{remainder}"
        lines[first_index] = replacement
        return "\n".join(lines)

    @classmethod
    def _is_closing_line(cls, line: str, custom_first_line: str = "") -> bool:
        stripped = line.strip()
        if not stripped:
            return False
        if custom_first_line and stripped.rstrip(",!.:").lower() == custom_first_line.rstrip(",!.:").lower():
            return True
        if cls._STANDALONE_CLOSING_RE.match(stripped):
            return True
        inline = cls._INLINE_CLOSING_RE.match(stripped)
        if inline:
            name = inline.group("name").strip()
            words = name.split()
            if 1 <= len(words) <= 4 and (
                not name.endswith(".") or bool(re.search(r"\b(?:[A-Za-z]|Jr|Sr)\.$", name))
            ):
                return True
        return False

    @classmethod
    def _is_signoff_name_line(cls, line: str, custom_first_line: str = "") -> bool:
        stripped = line.strip()
        if not stripped or len(stripped) > 40 or len(stripped.split()) > 4:
            return False
        if cls._is_closing_line(stripped, custom_first_line):
            return False
        if not re.match(r"^[A-Za-z][A-Za-z\s.'-]+$", stripped):
            return False
        if stripped.endswith(("!", "?")):
            return False
        if stripped.endswith(".") and not re.search(r"\b(?:[A-Za-z]|Jr|Sr)\.$", stripped):
            return False
        return True

    @classmethod
    def _strip_trailing_signoff_blocks(cls, lines: list[str], exact_signoff: str = "") -> list[str]:
        """Peel consecutive trailing closing/sign-off blocks from the end of a draft."""
        out = list(lines)
        custom_first = exact_signoff.splitlines()[0].strip() if exact_signoff.strip() else ""
        while out:
            while out and not out[-1].strip():
                out.pop()
            if not out:
                break
            last = out[-1].strip()
            if cls._is_closing_line(last, custom_first):
                out.pop()
                continue
            if cls._is_signoff_name_line(last, custom_first):
                prev_idx = len(out) - 2
                if prev_idx >= 0 and not out[prev_idx].strip():
                    prev_idx -= 1
                if prev_idx >= 0 and cls._is_closing_line(out[prev_idx], custom_first):
                    del out[prev_idx:]
                    continue
            break
        return out

    def _post_process_draft(
        self,
        draft: str,
        profile: UserStyleProfile,
        signoff: str | None = None,
        greeting: str | None = None,
        sender_first_name: str = "",
        recipient_first_name: str = "",
    ) -> str:
        """Clean up the draft: strip placeholders, markdown, leading Subject:, report headings, and deduplicate sign-off."""
        # Remove special tokens
        draft = re.sub(r"<\|im_end\|>", "", draft)
        draft = re.sub(r"<\|im_start\|>", "", draft)
        draft = re.sub(r"<\|.*?\|>", "", draft)

        # Strip leading "Subject:" line if present
        lines = draft.splitlines()
        while lines and lines[0].strip().lower().startswith("subject:"):
            lines.pop(0)
        # Also strip any leading blank lines after subject removal
        while lines and not lines[0].strip():
            lines.pop(0)
        draft = "\n".join(lines)

        # Strip markdown bold/heading markers
        draft = re.sub(r"\*\*(.+?)\*\*", r"\1", draft)  # **bold** -> bold
        draft = re.sub(r"^#{1,6}\s*(.+)$", r"\1", draft, flags=re.MULTILINE)  # ### heading -> heading
        draft = re.sub(r"`(.+?)`", r"\1", draft)  # `code` -> code

        # Strip common placeholders
        placeholders = [
            r"\{first_name\}",
            r"\[Name\]",
            r"\[Recipient\]",
            r"\(date if known\)",
            r"\[Date\]",
            r"\{date\}",
        ]
        for ph in placeholders:
            draft = re.sub(ph, "", draft, flags=re.IGNORECASE)

        # Report/ticket headings must not survive as headings in a human email.
        draft = self._strip_report_headings(draft)

        # A greeting that addresses the sender instead of the recipient is a
        # deterministic, cheap fix — no model call required.
        draft = self._repair_sender_salutation(
            draft, greeting, sender_first_name, recipient_first_name
        )

        # Deduplicate/collapse consecutive sign-off blocks at the end. A deterministic
        # context sign-off outranks the corpus-derived one so group/broadcast mail
        # never gets a 1:1 sign-off.
        exact_signoff = (signoff or "").strip() or profile.deterministic_stylometry.exact_signoff
        lines = self._strip_trailing_signoff_blocks(
            draft.rstrip().splitlines(), exact_signoff=exact_signoff or ""
        )
        draft_wo_trailing = "\n".join(lines).rstrip()
        if exact_signoff:
            draft = (
                draft_wo_trailing + "\n\n" + exact_signoff
                if draft_wo_trailing
                else exact_signoff
            )
        else:
            draft = draft_wo_trailing

        # Collapse multiple consecutive blank lines to at most 2
        draft = re.sub(r"\n{3,}", "\n\n", draft)

        return draft.strip()

    def generate_draft(
        self,
        profile: UserStyleProfile,
        cleaned_emails: list[CleanedSentEmail],
        intent_bullets: str,
        recipient_email: str | None = None,
        incoming_context: str | None = None,
        model_name: str | None = None,
        cc_recipients: list[str] | None = None,
        bcc_recipients: list[str] | None = None,
        recipient_profiles: dict[str, RecipientProfile] | None = None,
        context: dict[str, Any] | None = None,
        author_display_name: str | None = None,
    ) -> str:
        """Generate a personalized email draft with audience topology."""
        to_recipients = [recipient_email] if recipient_email else []
        cc_recipients = cc_recipients or []
        bcc_recipients = bcc_recipients or []

        # Resolve first_name for greeting
        first_name = self._resolve_first_name(recipient_email or "", recipient_profiles or {})

        # Retrieve few-shot examples
        query_text = " ".join([incoming_context or "", intent_bullets]).strip()
        recipient_domain = None
        if recipient_email:
            recipient_domain = recipient_email.split("@")[-1] if "@" in recipient_email else None

        # Determine target audience mode based on CC/BCC
        target_audience_mode: AudienceMode = "1on1_private"
        if cc_recipients:
            target_audience_mode = "group_cc"
        elif bcc_recipients and len(bcc_recipients) >= 2:
            target_audience_mode = "broadcast_bcc"

        if context is not None:
            # The deterministic resolver already filtered examples by audience; cap prompt examples at top 3.
            examples = list(context.get("examples") or [])[:3]
        else:
            examples = self.vector_store.retrieve_few_shot_examples(
                embedder=self.embedder,
                recipient_email=recipient_email,
                recipient_domain=recipient_domain,
                query_text=query_text,
                k=5,
                target_audience_mode=target_audience_mode,
            )[:3]

        # Build prompts with audience topology
        system_prompt = self._build_system_prompt(
            profile, examples, to_recipients, cc_recipients, bcc_recipients,
            recipient_profiles, first_name, context=context,
            author_display_name=author_display_name,
        )
        user_prompt = self._build_user_prompt(intent_bullets, incoming_context)

        # Try Ollama first with think=False (fast drafting mode)
        if model_name is None:
            model_name = self.settings.model_name

        resolved_signoff = str((context or {}).get("signoff") or "") or None
        resolved_greeting = str((context or {}).get("greeting") or "") or None
        sender_first_name = self._resolve_author_first_name(profile)
        for candidate_model in self.settings.ollama_models:
            try:
                return self._generate_with_ollama(
                    model_name=candidate_model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    profile=profile,
                    think=False,  # Fast drafting mode
                    signoff=resolved_signoff,
                    greeting=resolved_greeting,
                    sender_first_name=sender_first_name,
                    recipient_first_name=first_name,
                )
            except DrafterUnavailable:
                continue

        # Fallback to transformers if available
        if (self.settings.exported_model_dir / "config.json").is_file():
            try:
                return self._generate_with_transformers(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    profile=profile,
                    signoff=resolved_signoff,
                    greeting=resolved_greeting,
                    sender_first_name=sender_first_name,
                    recipient_first_name=first_name,
                )
            except DrafterUnavailable:
                pass

        raise DrafterUnavailable("No local inference runtime available for draft generation")

    @staticmethod
    def _resolve_author_first_name(profile: UserStyleProfile) -> str:
        """Derive the author's first name from the persona's exact sign-off.

        The sign-off is the one place the author identity is recorded in the
        profile ("Best,\\nAlex" -> "Alex"), so it is the reliable source when no
        account display name is available.
        """
        signoff = str(profile.deterministic_stylometry.exact_signoff or "").strip()
        if not signoff:
            return ""
        last_line = signoff.splitlines()[-1].strip()
        token = last_line.split()[0] if last_line else ""
        return token if token.isalpha() else ""

    def revise_email_draft(
        self,
        profile: UserStyleProfile,
        subject: str,
        body: str,
        tweak_instruction: str,
        to_recipients: list[str],
        cc_recipients: list[str],
        bcc_recipients: list[str],
        context: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """Revise only the content/tone of a pending email and return subject/body JSON."""
        endpoint = f"{self.settings.ollama_url.rstrip('/')}/api/chat"
        system_prompt = (
            "You revise an existing email draft. Apply only the user's requested tone/content change. "
            "Preserve facts, commitments, dates, recipients, and audience topology. Do not add boilerplate, "
            "SLA/severity blocks, new claims, or unrelated content. Return only JSON with string keys subject and body.\n\n"
            "Write plain-text human emails ONLY. Never use Markdown formatting (**bold**, *italics*, ### headings, code blocks).\n\n"
            "Write flowing, conversational paragraphs. Never write report/ticket headings or field labels such as "
            '"Project Deadline", "Severity Score", "SLA allowed hours", "Request", "Confirmation" or "Outstanding Issues".\n\n'
            f"USER STYLE PROFILE:\n{self._format_style_profile(profile)}"
        )
        user_prompt = (
            f"To: {', '.join(to_recipients)}\nCc: {', '.join(cc_recipients)}\n"
            f"Bcc: {', '.join(bcc_recipients)}\n"
            f"Audience type: {(context or {}).get('audience_type', '1on1_private')}\n\n"
            f"Current subject:\n{subject}\n\n"
            f"Current body:\n{body}\n\nUser's revision instruction:\n{tweak_instruction}\n\n"
            'Return exactly {"subject":"...","body":"...".}'
        )
        resolution_text = self._format_resolution_context(context)
        if resolution_text:
            system_prompt += "\n\n" + resolution_text
        resolved_signoff = str((context or {}).get("signoff") or "") or None
        last_error = "No local inference runtime available for draft revision"
        for model_name in self.settings.ollama_models:
            try:
                response = httpx.post(
                    endpoint,
                    json={
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "format": "json",
                        "think": False,
                        "stream": False,
                        "options": {"temperature": 0.2, "top_p": 0.8, "top_k": 20, "num_ctx": self.settings.ollama_num_ctx},
                    },
                    timeout=120,
                )
                if response.status_code == 404:
                    last_error = f"Ollama model '{model_name}' not installed"
                    continue
                response.raise_for_status()
                content = response.json().get("message", {}).get("content", "")
                content = re.sub(r"thinking.*?\*/", "", content, flags=re.DOTALL).strip()
                start, end = content.find("{"), content.rfind("}")
                if start < 0 or end < start:
                    raise ValueError("Model response did not contain a JSON object.")
                revised = json.loads(content[start:end + 1])
                revised_subject = revised.get("subject")
                revised_body = revised.get("body")
                if not isinstance(revised_subject, str) or not isinstance(revised_body, str):
                    raise ValueError("Model response must contain string subject and body fields.")
                # Post-process the revised body too
                revised_body = self._post_process_draft(revised_body, profile, signoff=resolved_signoff)
                return {"subject": revised_subject.strip(), "body": revised_body.strip()}
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                last_error = str(exc)
        raise DrafterUnavailable(f"Draft revision failed: {last_error}")

    def _generate_with_ollama(
        self,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        profile: UserStyleProfile,
        think: bool = False,
        signoff: str | None = None,
        greeting: str | None = None,
        sender_first_name: str = "",
        recipient_first_name: str = "",
    ) -> str:
        """Generate draft using local Ollama with think parameter."""
        endpoint = f"{self.settings.ollama_url.rstrip('/')}/api/chat"
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        options = {
            "temperature": 0.7 if not think else 0.6,
            "top_p": 0.8 if not think else 0.95,
            "top_k": 20,
            "num_ctx": self.settings.ollama_num_ctx,
        }
        if think:
            options["think"] = True

        try:
            response = httpx.post(
                endpoint,
                json={
                    "model": model_name,
                    "messages": messages,
                    "stream": False,
                    "options": options,
                },
                timeout=180 if think else 120,
            )
        except httpx.HTTPError as exc:
            # Ollama not running / unreachable is a "no runtime" condition, not a crash.
            raise DrafterUnavailable(f"Ollama unreachable at {endpoint}: {exc}") from exc

        if response.status_code == 404:
            raise DrafterUnavailable(f"Ollama model '{model_name}' not installed")
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise DrafterUnavailable(f"Ollama request for '{model_name}' failed: {exc}") from exc

        result = response.json()
        content = result.get("message", {}).get("content", "")

        # Strip thinking blocks if present (qwen3 thinking mode)
        if think and "thinking" in content and "*/" in content:
            # Extract only the non-thinking part
            content = re.sub(r"thinking.*?\*/", "", content, flags=re.DOTALL).strip()

        if not content:
            raise DrafterUnavailable("Ollama returned empty response")

        draft = self._repair_json(content)
        return self._post_process_draft(
            draft,
            profile,
            signoff=signoff,
            greeting=greeting,
            sender_first_name=sender_first_name,
            recipient_first_name=recipient_first_name,
        )

    def _generate_with_transformers(
        self,
        system_prompt: str,
        user_prompt: str,
        profile: UserStyleProfile,
        signoff: str | None = None,
        greeting: str | None = None,
        sender_first_name: str = "",
        recipient_first_name: str = "",
    ) -> str:
        """Generate draft using local Transformers model."""
        try:
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer
            from peft import PeftModel
        except ImportError as exc:
            raise DrafterUnavailable(f"Transformers dependencies not available: {exc}")

        tokenizer = AutoTokenizer.from_pretrained(
            "Qwen/Qwen2.5-3B-Instruct", trust_remote_code=True
        )

        base_model = AutoModelForCausalLM.from_pretrained(
            "Qwen/Qwen2.5-3B-Instruct",
            dtype=torch.bfloat16 if torch.cuda.is_available() else torch.float32,
            device_map="auto" if torch.cuda.is_available() else None,
            trust_remote_code=True,
            low_cpu_mem_usage=True,
        )

        adapter_path = self.settings.adapter_model_dir
        if not (adapter_path / "adapter_config.json").exists():
            adapter_path = self.settings.project_root / "checkpoints" / "qwen-email-sft-best"

        if (adapter_path / "adapter_config.json").exists():
            model = PeftModel.from_pretrained(base_model, str(adapter_path))
            model = model.merge_and_unload()
        else:
            model = base_model

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        prompt = tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )

        device = next(model.parameters()).device
        inputs = tokenizer(prompt, return_tensors="pt").to(device)

        with torch.no_grad():
            outputs = model.generate(
                **inputs,
                max_new_tokens=512,
                temperature=0.7,
                top_p=0.9,
                do_sample=True,
                repetition_penalty=1.1,
                pad_token_id=tokenizer.eol_token_id,
            )

        generated_ids = outputs[0][inputs["input_ids"].shape[1] :]
        content = tokenizer.decode(generated_ids, skip_special_tokens=True).strip()

        draft = self._repair_json(content)
        return self._post_process_draft(
            draft,
            profile,
            signoff=signoff,
            greeting=greeting,
            sender_first_name=sender_first_name,
            recipient_first_name=recipient_first_name,
        )
