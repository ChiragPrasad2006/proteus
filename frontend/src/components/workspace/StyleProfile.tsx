import { Check, ChevronDown, Copy, Download, LoaderCircle, Pencil, RefreshCw, RotateCcw, X } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Modal } from '@/components/ui/Modal'
import { IconButton } from '@/components/ui/IconButton'
import { api } from '@/lib/api'
import { forgetRule, getPilotMetrics, listRecipientRules, resetProfile, updateRule, type RecipientRule } from '@/lib/localAdapter'
import { cn } from '@/lib/utils'
import { useActiveAccount, useAppStore } from '@/stores/useAppStore'
import { toast } from '@/stores/useToastStore'
import { useWorkspaceUI } from '@/stores/useWorkspaceUI'
import type { AudienceMode, McpAuditEntry, McpClientConfig, McpSendPolicy, McpSettings } from '@/types'

const MCP_POLICIES: { value: McpSendPolicy; label: string; copy: string }[] = [
  { value: 'stage_only', label: 'Stage-Only', copy: 'Agents can stage and tweak drafts, but never send. You review and send from this workspace.' },
  { value: 'approved_contacts', label: 'Approved Contacts', copy: 'Agents may send only when every recipient already has a sent-mail profile in this account. New contacts still need your approval.' },
  { value: 'full_auto', label: 'Full Auto', copy: 'Agents may send any staged draft after an explicit confirmation. Use with care.' },
]

const AUDIENCE_TABS: { mode: AudienceMode; label: string; copy: string }[] = [
  { mode: '1on1_private', label: '1:1 Private', copy: 'One recipient, no copies. Proteus uses your personal voice for this relationship — your usual greeting, your exact sign-off, and the directness you normally use with them.' },
  { mode: 'group_cc', label: 'Group CC', copy: 'A shared audience. Proteus writes for the whole group: inclusive greetings, neutral asides, and nothing that assumes a private context between you and one reader.' },
  { mode: 'broadcast_bcc', label: 'Broadcast BCC', copy: 'Hidden recipients. Proteus keeps the tone impersonal and uniform — no single person is addressed, and the letter reads the same for everyone who receives it.' },
]

interface RuleRow {
  rule_id: string
  text: string
  scope: 'global' | 'recipient'
  recipient_email?: string
}

/** Paper slide-over sheet with the real stylometry fingerprint and learned rules. */
export function StyleProfile() {
  const open = useWorkspaceUI((state) => state.profileOpen)
  const setOpen = useWorkspaceUI((state) => state.setProfileOpen)
  const profile = useAppStore((state) => state.styleProfile)
  const setStyleProfile = useAppStore((state) => state.setStyleProfile)
  const accountId = useAppStore((state) => state.activeAccountId)
  const account = useActiveAccount()

  const [tab, setTab] = useState<AudienceMode>('1on1_private')
  const [building, setBuilding] = useState(false)
  const [resyncing, setResyncing] = useState(false)
  const [resetOpen, setResetOpen] = useState(false)
  const [resetting, setResetting] = useState(false)
  const [recipientRules, setRecipientRules] = useState<RecipientRule[]>([])
  const [rulesLoading, setRulesLoading] = useState(false)
  // Render-phase adjustment: reload per-recipient rules whenever the drawer opens.
  const [rulesAccount, setRulesAccount] = useState<string | null>(null)
  const rulesKey = open && accountId ? accountId : null
  if (rulesKey !== rulesAccount) {
    setRulesAccount(rulesKey)
    setRecipientRules([])
    setRulesLoading(true)
  }
  const [editingRule, setEditingRule] = useState<string | null>(null)
  const [editText, setEditText] = useState('')
  const [mcpSettings, setMcpSettings] = useState<McpSettings | null>(null)
  const [mcpLoadedFor, setMcpLoadedFor] = useState<string | null>(null)
  const [mcpSaving, setMcpSaving] = useState(false)
  const [connectOpen, setConnectOpen] = useState(false)
  const [activityOpen, setActivityOpen] = useState(false)
  const [clientConfig, setClientConfig] = useState<McpClientConfig | null>(null)
  const [configLoading, setConfigLoading] = useState(false)
  const [copiedConfig, setCopiedConfig] = useState(false)
  const [copiedSkill, setCopiedSkill] = useState(false)
  const [auditEntries, setAuditEntries] = useState<McpAuditEntry[]>([])
  const [auditLoading, setAuditLoading] = useState(false)
  const [auditError, setAuditError] = useState(false)
  // Render-phase adjustment: reset loading state when the relevant panel opens.
  const [configForOpen, setConfigForOpen] = useState(false)
  if (open !== configForOpen) {
    setConfigForOpen(open)
    if (open) setConfigLoading(true)
  }
  const auditKey = open && accountId && activityOpen ? `${accountId}:${activityOpen}` : null
  const [auditLoadedKey, setAuditLoadedKey] = useState<string | null>(null)
  if (auditKey !== auditLoadedKey) {
    setAuditLoadedKey(auditKey)
    setAuditEntries([])
    setAuditError(false)
    setAuditLoading(Boolean(auditKey))
  }

  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => { if (event.key === 'Escape') setOpen(false) }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [open, setOpen])

  // MCP agent controls are account-scoped server state: load on drawer open.
  useEffect(() => {
    if (!open || !accountId) return
    let cancelled = false
    api.mcpSettings(accountId)
      .then((settings) => { if (!cancelled) { setMcpSettings(settings); setMcpLoadedFor(accountId) } })
      .catch(() => { if (!cancelled) { setMcpSettings(null); setMcpLoadedFor(accountId) } })
    return () => { cancelled = true }
  }, [open, accountId])

  // Read-only MCP client config is global: load once per drawer open.
  useEffect(() => {
    if (!open) return
    let cancelled = false
    api.getMcpClientConfig()
      .then((config) => { if (!cancelled) setClientConfig(config) })
      .catch(() => { if (!cancelled) setClientConfig(null) })
      .finally(() => { if (!cancelled) setConfigLoading(false) })
    return () => { cancelled = true }
  }, [open])

  // Recent MCP activity is account-scoped: load when its panel is opened.
  useEffect(() => {
    if (!auditKey || !accountId) return
    let cancelled = false
    api.getMcpAudit(10, accountId)
      .then((result) => { if (!cancelled) { setAuditEntries(result.entries); setAuditError(false) } })
      .catch(() => { if (!cancelled) { setAuditEntries([]); setAuditError(true) } })
      .finally(() => { if (!cancelled) setAuditLoading(false) })
    return () => { cancelled = true }
  }, [auditKey, accountId])

  // Per-recipient rules are server state: fetch them once per drawer open.
  useEffect(() => {
    if (!rulesAccount) return
    let cancelled = false
    listRecipientRules(rulesAccount)
      .then((rules) => { if (!cancelled) setRecipientRules(rules) })
      .catch(() => { if (!cancelled) setRecipientRules([]) })
      .finally(() => { if (!cancelled) setRulesLoading(false) })
    return () => { cancelled = true }
  }, [rulesAccount])

  if (!open) return null

  // Never show a previous account's settings while the new fetch is in flight.
  const activeMcp = mcpLoadedFor === accountId ? mcpSettings : null

  const close = () => setOpen(false)

  const patchMcpSettings = async (patch: { send_policy?: McpSendPolicy; black_box_mode?: boolean }) => {
    if (!accountId || mcpSaving) return
    setMcpSaving(true)
    try {
      const next = await api.updateMcpSettings(patch, accountId)
      setMcpSettings(next)
      setMcpLoadedFor(accountId)
      toast('MCP agent controls updated.')
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not update MCP agent controls.', 'warning', 6000)
    } finally {
      setMcpSaving(false)
    }
  }

  const copyText = async (text: string, setFlag: (value: boolean) => void) => {
    try {
      await navigator.clipboard.writeText(text)
      setFlag(true)
      window.setTimeout(() => setFlag(false), 2000)
      toast('Copied to clipboard.')
    } catch {
      toast('Could not copy to clipboard.', 'warning', 6000)
    }
  }

  const downloadSkill = () => {
    if (!clientConfig?.skill_md_content) return
    const blob = new Blob([clientConfig.skill_md_content], { type: 'text/markdown' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = 'SKILL.md'
    anchor.click()
    URL.revokeObjectURL(url)
    toast('SKILL.md downloaded.')
  }

  const formatAuditTime = (value: string) => {
    const date = new Date(value)
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
  }

  const outcomeTone = (outcome: string) => (
    outcome === 'sent' || outcome === 'staged' || outcome === 'tweaked' || outcome === 'discarded'
      ? 'border-foam-ink/40 text-foam-ink'
      : 'border-ember-ink/40 text-ember-ink'
  )

  const refreshProfile = async () => {
    if (!accountId) return
    try {
      setStyleProfile(await api.profile(accountId))
    } catch {
      setStyleProfile(null)
    }
  }

  const buildProfile = async () => {
    if (!accountId || building) return
    setBuilding(true)
    try {
      const result = await api.buildProfile(false, accountId)
      setStyleProfile(result)
      toast(result.global_style_card.source === 'heuristic'
        ? 'Saved a style profile from writing statistics.'
        : 'Style profile calibrated from your sent mail.', 'success')
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not build the profile yet.', 'warning', 6000)
    } finally {
      setBuilding(false)
    }
  }

  const resyncMailbox = async () => {
    if (!accountId || resyncing) return
    setResyncing(true)
    try {
      await api.startInitialSync(true, accountId)
      window.dispatchEvent(new Event('proteus:initial-sync-started'))
      toast('Re-syncing mailbox vectors, personas & inbox cache…')
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not start mailbox re-sync.', 'warning', 6000)
    } finally {
      setResyncing(false)
    }
  }

  const exportProfile = () => {
    if (!profile) return
    const blob = new Blob([JSON.stringify(profile, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `proteus-style-profile-${account?.email ?? 'account'}.json`
    anchor.click()
    URL.revokeObjectURL(url)
    toast('Profile exported as JSON.')
  }

  const exportPilotMetrics = async () => {
    if (!accountId) return
    try {
      const metrics = await getPilotMetrics(accountId)
      const blob = new Blob([JSON.stringify(metrics, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = 'proteus-local-usage-metrics.json'
      anchor.click()
      URL.revokeObjectURL(url)
      toast('Local usage metrics exported as JSON.')
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not export local usage metrics.', 'warning', 6000)
    }
  }

  const saveEdit = async (row: RuleRow) => {
    const text = editText.trim()
    if (!accountId || !text) return
    try {
      await updateRule(accountId, row.rule_id, text, row.scope)
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not edit the rule.', 'warning', 6000)
      return
    }
    setEditingRule(null)
    await Promise.all([refreshProfile(), reloadRecipientRules()])
    toast('Rule updated.')
  }

  const forget = async (row: RuleRow) => {
    if (!accountId) return
    try {
      await forgetRule(accountId, row.rule_id, row.scope)
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not forget the rule.', 'warning', 6000)
      return
    }
    await Promise.all([refreshProfile(), reloadRecipientRules()])
    toast('Rule forgotten.')
  }

  const reloadRecipientRules = async () => {
    if (!accountId) return
    try {
      setRecipientRules(await listRecipientRules(accountId))
    } catch {
      setRecipientRules([])
    }
  }

  const confirmReset = async () => {
    if (!accountId || resetting) return
    setResetting(true)
    try {
      setStyleProfile(await resetProfile(accountId))
      await reloadRecipientRules()
      toast('Style profile reset.', 'success')
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not reset the profile.', 'warning', 6000)
    } finally {
      setResetting(false)
      setResetOpen(false)
    }
  }

  const globalRules: RuleRow[] = (profile?.global_learned_rules ?? []).map((text, index) => ({
    rule_id: `global:${index}`,
    text,
    scope: 'global',
  }))
  const recipientRuleRows: RuleRow[] = recipientRules.map((rule) => ({
    rule_id: rule.rule_id,
    text: rule.text,
    scope: 'recipient',
    recipient_email: rule.recipient_email,
  }))

  const renderRule = (row: RuleRow) => {
    const isEditing = editingRule === row.rule_id
    return (
      <li key={row.rule_id} className="rounded-card border border-ink-hairline bg-white/30 p-3">
        {isEditing ? (
          <div className="flex items-center gap-2">
            <input
              value={editText}
              onChange={(event) => setEditText(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') void saveEdit(row)
                if (event.key === 'Escape') setEditingRule(null)
              }}
              aria-label="Edit rule"
              className="min-w-0 flex-1 rounded-card border border-ink-hairline bg-paper px-2.5 py-1.5 text-[13px] focus:border-ink/60 focus:outline-none"
            />
            <button
              type="button"
              onClick={() => void saveEdit(row)}
              className="shrink-0 rounded-pill bg-ink px-3 py-1.5 text-[12px] font-medium text-paper hover:bg-send-hover"
            >
              Save
            </button>
          </div>
        ) : (
          <div className="flex items-start justify-between gap-3">
            <p className="min-w-0 text-[13px] leading-relaxed">
              “{row.text}”
              {row.recipient_email ? <span className="ml-1.5 font-mono text-[12px] text-ink-faint">{row.recipient_email}</span> : null}
            </p>
            <div className="flex shrink-0 items-center gap-1">
              <IconButton label="Edit rule" surface="paper" className="h-7 w-7" onClick={() => { setEditingRule(row.rule_id); setEditText(row.text) }}>
                <Pencil className="h-3 w-3" />
              </IconButton>
              <button
                type="button"
                onClick={() => void forget(row)}
                className="rounded-pill border border-ink-hairline px-2.5 py-1 text-[12px] text-ink-muted hover:border-ink/50 hover:text-ink"
              >
                Forget
              </button>
            </div>
          </div>
        )}
      </li>
    )
  }

  const stylometry = profile?.deterministic_stylometry
  const styleCard = profile?.global_style_card
  const topGreeting = stylometry?.top_greetings?.[0]

  return (
    <div className="fixed inset-0 z-[65] flex justify-end bg-ink/50" onMouseDown={(event) => { if (event.target === event.currentTarget) close() }}>
      <aside role="dialog" aria-modal="true" aria-label="Style Profile" className="on-paper flex h-full w-full max-w-[440px] flex-col overflow-y-auto border-l border-ink-hairline bg-paper text-ink">
        <div className="sticky top-0 z-10 flex items-center gap-3 border-b border-ink-hairline bg-paper px-5 py-4">
          <img src="/art/proteus-face.webp" alt="" aria-hidden className="engraving-multiply h-10 w-10 rounded-pill object-cover" />
          <div className="min-w-0 flex-1">
            <h2 className="font-display text-xl leading-tight">Style Profile</h2>
            <p className="truncate font-mono text-[12px] text-ink-muted">{account?.email ?? 'No account'}</p>
          </div>
          <IconButton label="Close Style Profile" surface="paper" onClick={close}>
            <X className="h-4 w-4" />
          </IconButton>
        </div>

        {!profile ? (
          <div className="flex flex-1 flex-col items-center justify-center px-8 text-center">
            <img src="/art/proteus-waves.webp" alt="" aria-hidden className="engraving-multiply mb-4 h-20 w-32 object-contain opacity-60" />
            <p className="font-display text-xl">No style profile yet</p>
            <p className="mt-2 text-[13px] leading-relaxed text-ink-muted">Connect a mailbox, then calibrate Proteus’s voice from your sent emails.</p>
            <button
              type="button"
              onClick={() => void buildProfile()}
              disabled={building || !account?.mailboxConnected}
              className="mt-5 inline-flex items-center gap-2 rounded-pill bg-ink px-5 py-2.5 text-[13px] font-medium text-paper hover:bg-send-hover disabled:opacity-50"
            >
              {building ? <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden /> : null}
              {building ? 'Calibrating…' : 'Calibrate voice'}
            </button>
            {!account?.mailboxConnected ? <p className="mt-3 text-[12px] text-ink-faint">Unlock the mailbox first.</p> : null}
          </div>
        ) : (
          <div className="flex-1 space-y-6 px-5 py-5">
            {styleCard?.source === 'heuristic' ? (
              <div className="rounded-card border border-ink-hairline bg-white/30 p-3">
                <p className="text-[13px] font-medium">Calibrated from writing statistics</p>
                <p className="mt-1 text-[12px] leading-relaxed text-ink-muted">This profile uses patterns measured in your sent email. Recalibrate to try local model analysis again.</p>
                <button
                  type="button"
                  onClick={() => void buildProfile()}
                  disabled={building}
                  className="mt-2 rounded-pill border border-ink-hairline px-3 py-1 text-[12px] hover:border-ink/50 disabled:opacity-50"
                >
                  {building ? 'Calibrating…' : 'Recalibrate voice'}
                </button>
              </div>
            ) : null}
            {/* Stylometry fingerprint */}
            <section>
              <h3 className="font-mono text-[12px] uppercase tracking-[0.14em] text-ink-muted">Stylometry fingerprint</h3>
              <dl className="mt-3 grid grid-cols-2 gap-2.5">
                <div className="rounded-card border border-ink-hairline bg-white/30 p-3">
                  <dt className="font-mono text-[12px] text-ink-muted">Top greeting</dt>
                  <dd className="mt-1 text-[13px] font-medium">{topGreeting ? `${topGreeting.pattern} · ${Math.round(topGreeting.pct)}%` : '—'}</dd>
                </div>
                <div className="rounded-card border border-ink-hairline bg-white/30 p-3">
                  <dt className="font-mono text-[12px] text-ink-muted">Exact sign-off</dt>
                  <dd className="mt-1 truncate text-[13px] font-medium" title={stylometry?.exact_signoff}>{stylometry?.exact_signoff || '—'}</dd>
                </div>
                <div className="rounded-card border border-ink-hairline bg-white/30 p-3">
                  <dt className="font-mono text-[12px] text-ink-muted">Avg sentence</dt>
                  <dd className="mt-1 text-[13px] font-medium">{stylometry ? `${stylometry.avg_sentence_length_words.toFixed(1)} words` : '—'}</dd>
                </div>
                <div className="rounded-card border border-ink-hairline bg-white/30 p-3">
                  <dt className="font-mono text-[12px] text-ink-muted">Avg email</dt>
                  <dd className="mt-1 text-[13px] font-medium">{stylometry ? `${Math.round(stylometry.avg_email_length_words)} words` : '—'}</dd>
                </div>
              </dl>
              {styleCard ? (
                <div className="mt-2.5 flex flex-wrap gap-1.5">
                  {[styleCard.formality, styleCard.tone, styleCard.directness ? `${styleCard.directness} directness` : '', styleCard.vocabulary_level].filter(Boolean).map((descriptor) => (
                    <span key={descriptor} className="rounded-pill border border-ink-hairline px-3 py-1 text-[12px] text-ink-muted">{descriptor}</span>
                  ))}
                </div>
              ) : null}
              <p className="mt-3 font-mono text-[12px] text-ink-muted">
                {profile.corpus_statistics.total_sent_emails} sent emails · {profile.corpus_statistics.clean_emails_retained} retained · {globalRules.length} global rules
              </p>
            </section>

            {/* Learned rules */}
            <section>
              <h3 className="font-mono text-[12px] uppercase tracking-[0.14em] text-ink-muted">Global rules</h3>
              {globalRules.length === 0 ? (
                <p className="mt-2 text-[13px] leading-relaxed text-ink-muted">No global rules yet. Proteus learns atomic rules from the edits you make before sending.</p>
              ) : (
                <ul className="mt-2.5 space-y-2">{globalRules.map(renderRule)}</ul>
              )}
            </section>

            <section>
              <h3 className="font-mono text-[12px] uppercase tracking-[0.14em] text-ink-muted">Per-recipient rules</h3>
              {rulesLoading ? (
                <p className="mt-2 text-[13px] text-ink-muted">Loading…</p>
              ) : recipientRuleRows.length === 0 ? (
                <p className="mt-2 text-[13px] leading-relaxed text-ink-muted">No recipient-specific rules yet. They appear after Proteus learns an edit pattern for a particular person.</p>
              ) : (
                <ul className="mt-2.5 space-y-2">{recipientRuleRows.map(renderRule)}</ul>
              )}
            </section>

            {/* Audience tabs */}
            <section>
              <h3 className="font-mono text-[12px] uppercase tracking-[0.14em] text-ink-muted">Audience adaptation</h3>
              <div className="mt-2.5 flex gap-1 rounded-card border border-ink-hairline p-1" role="tablist" aria-label="Audience modes">
                {AUDIENCE_TABS.map((item) => (
                  <button
                    key={item.mode}
                    type="button"
                    role="tab"
                    aria-selected={tab === item.mode}
                    onClick={() => setTab(item.mode)}
                    className={cn('flex-1 rounded-[2px] px-2 py-1.5 text-[12px] font-medium transition-colors', tab === item.mode ? 'bg-ink text-paper' : 'text-ink-muted hover:bg-ink/5')}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
              <p className="mt-2.5 text-[13px] leading-relaxed text-ink-muted">{AUDIENCE_TABS.find((item) => item.mode === tab)?.copy}</p>
            </section>

            {/* MCP agent controls */}
            <section>
              <h3 className="font-mono text-[12px] uppercase tracking-[0.14em] text-ink-muted">MCP agent controls</h3>
              <p className="mt-2 text-[13px] leading-relaxed text-ink-muted">Choose what external MCP agents may do with staged drafts for this account.</p>
              <div className="mt-2.5">
                <p className="font-mono text-[12px] text-ink-muted">Send policy</p>
                <div className="mt-1.5 flex gap-1 rounded-card border border-ink-hairline p-1" role="radiogroup" aria-label="MCP send policy">
                  {MCP_POLICIES.map((item) => (
                    <button
                      key={item.value}
                      type="button"
                      role="radio"
                      aria-checked={activeMcp?.send_policy === item.value}
                      disabled={!activeMcp || mcpSaving}
                      onClick={() => void patchMcpSettings({ send_policy: item.value })}
                      className={cn('flex-1 rounded-[2px] px-2 py-1.5 text-[12px] font-medium transition-colors disabled:opacity-50', activeMcp?.send_policy === item.value ? 'bg-ink text-paper' : 'text-ink-muted hover:bg-ink/5')}
                    >
                      {item.label}
                    </button>
                  ))}
                </div>
                <p className="mt-2 text-[13px] leading-relaxed text-ink-muted">{MCP_POLICIES.find((item) => item.value === activeMcp?.send_policy)?.copy}</p>
              </div>
              <div className="mt-4 flex items-start justify-between gap-3 rounded-card border border-ink-hairline bg-white/30 p-3">
                <div className="min-w-0">
                  <p className="text-[13px] font-medium">Black Box Mode</p>
                  <p className="mt-1 text-[12px] leading-relaxed text-ink-muted">Hide draft subject and body from external MCP agents (link-only handoff)</p>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={Boolean(activeMcp?.black_box_mode)}
                  aria-label="Black Box Mode"
                  disabled={!activeMcp || mcpSaving}
                  onClick={() => void patchMcpSettings({ black_box_mode: !activeMcp?.black_box_mode })}
                  className={cn('relative mt-0.5 h-6 w-11 shrink-0 rounded-pill border transition-colors disabled:opacity-50', activeMcp?.black_box_mode ? 'border-ink bg-ink' : 'border-ink-hairline bg-paper')}
                >
                  <span className={cn('absolute top-1/2 h-4 w-4 -translate-y-1/2 rounded-pill transition-all', activeMcp?.black_box_mode ? 'left-[22px] bg-paper' : 'left-[3px] bg-ink/50')} aria-hidden />
                </button>
              </div>

              {/* Connect External Agent (MCP) */}
              <div className="mt-4 rounded-card border border-ink-hairline bg-white/30">
                <button
                  type="button"
                  onClick={() => setConnectOpen((value) => !value)}
                  aria-expanded={connectOpen}
                  className="flex w-full items-center justify-between gap-3 px-3 py-2.5 text-left text-[13px] font-medium"
                >
                  Connect External Agent (MCP)
                  <ChevronDown className={cn('h-4 w-4 shrink-0 text-ink-muted transition-transform', connectOpen ? 'rotate-180' : '')} aria-hidden />
                </button>
                {connectOpen ? (
                  <div className="space-y-3 border-t border-ink-hairline px-3 py-3">
                    <ol className="list-decimal space-y-1 pl-4 text-[12px] leading-relaxed text-ink-muted">
                      <li>Keep Proteus running locally.</li>
                      <li>Paste the config into Antigravity, Codex, or Claude Desktop <span className="font-mono">mcp_config.json</span>.</li>
                      <li>Drop <span className="font-mono">SKILL.md</span> into your agent&apos;s skills folder.</li>
                    </ol>
                    {configLoading ? (
                      <p className="text-[12px] text-ink-muted">Loading MCP config…</p>
                    ) : clientConfig ? (
                      <>
                        <div className="overflow-x-auto rounded-card border border-ink-hairline bg-paper p-2.5">
                          <pre className="whitespace-pre font-mono text-[12px] leading-relaxed text-ink">{clientConfig.mcp_config_json}</pre>
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <button
                            type="button"
                            onClick={() => void copyText(clientConfig.mcp_config_json, setCopiedConfig)}
                            className="inline-flex items-center gap-1.5 rounded-pill border border-ink-hairline px-3 py-1.5 text-[12px] font-medium text-ink hover:border-ink/50 hover:bg-ink/5"
                          >
                            {copiedConfig ? <Check className="h-3.5 w-3.5" aria-hidden /> : <Copy className="h-3.5 w-3.5" aria-hidden />}
                            {copiedConfig ? 'Copied' : 'Copy MCP Config'}
                          </button>
                          <button
                            type="button"
                            onClick={() => void copyText(clientConfig.skill_md_content, setCopiedSkill)}
                            disabled={!clientConfig.skill_md_content}
                            className="inline-flex items-center gap-1.5 rounded-pill border border-ink-hairline px-3 py-1.5 text-[12px] font-medium text-ink hover:border-ink/50 hover:bg-ink/5 disabled:opacity-50"
                          >
                            {copiedSkill ? <Check className="h-3.5 w-3.5" aria-hidden /> : <Copy className="h-3.5 w-3.5" aria-hidden />}
                            {copiedSkill ? 'Copied' : 'Copy SKILL.md'}
                          </button>
                          <button
                            type="button"
                            onClick={downloadSkill}
                            disabled={!clientConfig.skill_md_content}
                            className="inline-flex items-center gap-1.5 rounded-pill border border-ink-hairline px-3 py-1.5 text-[12px] font-medium text-ink hover:border-ink/50 hover:bg-ink/5 disabled:opacity-50"
                          >
                            <Download className="h-3.5 w-3.5" aria-hidden /> Download SKILL.md
                          </button>
                        </div>
                      </>
                    ) : (
                      <p className="text-[12px] leading-relaxed text-ink-muted">MCP config is not available right now. Make sure the local backend is running.</p>
                    )}
                  </div>
                ) : null}
              </div>

              {/* Recent MCP Activity */}
              <div className="mt-3 rounded-card border border-ink-hairline bg-white/30">
                <button
                  type="button"
                  onClick={() => setActivityOpen((value) => !value)}
                  aria-expanded={activityOpen}
                  className="flex w-full items-center justify-between gap-3 px-3 py-2.5 text-left text-[13px] font-medium"
                >
                  Recent MCP Activity
                  <ChevronDown className={cn('h-4 w-4 shrink-0 text-ink-muted transition-transform', activityOpen ? 'rotate-180' : '')} aria-hidden />
                </button>
                {activityOpen ? (
                  <div className="border-t border-ink-hairline px-3 py-3">
                    {auditLoading ? (
                      <p className="text-[12px] text-ink-muted">Loading activity…</p>
                    ) : auditError ? (
                      <p className="text-[12px] leading-relaxed text-ink-muted">MCP activity is not available right now. Make sure the local backend is running.</p>
                    ) : auditEntries.length === 0 ? (
                      <p className="text-[12px] leading-relaxed text-ink-muted">No MCP activity yet. External agent calls appear here with zero email content.</p>
                    ) : (
                      <ul className="space-y-2">
                        {auditEntries.map((entry) => (
                          <li key={entry.id} className="flex items-start justify-between gap-2 rounded-card border border-ink-hairline px-2.5 py-2">
                            <div className="min-w-0">
                              <p className="font-mono text-[12px] text-ink">{entry.tool_name}</p>
                              <p className="mt-0.5 font-mono text-[12px] text-ink-muted">{formatAuditTime(entry.timestamp)}</p>
                            </div>
                            <div className="flex shrink-0 flex-col items-end gap-1">
                              <span className={cn('rounded-[2px] border px-1.5 py-0.5 font-mono text-[12px]', outcomeTone(entry.outcome))}>{entry.outcome}</span>
                              <span className="font-mono text-[12px] text-ink-muted">{entry.privacy_mode === 'black_box' ? 'Black Box' : 'Standard'}</span>
                            </div>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                ) : null}
              </div>
            </section>

            {/* Export / reset */}
            <section className="space-y-2.5 border-t border-ink-hairline pt-5">
              <div className="flex flex-wrap items-center gap-2.5">
                <button
                  type="button"
                  onClick={() => void resyncMailbox()}
                  disabled={resyncing || !account?.mailboxConnected}
                  className="inline-flex items-center gap-2 rounded-pill border border-ink-hairline px-4 py-2 text-[13px] font-medium text-ink hover:border-ink/50 hover:bg-ink/5 disabled:opacity-50"
                >
                  {resyncing ? <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden /> : <RefreshCw className="h-4 w-4" aria-hidden />}
                  Re-sync mailbox
                </button>
                <button type="button" onClick={exportProfile} className="inline-flex items-center gap-2 rounded-pill border border-ink-hairline px-4 py-2 text-[13px] font-medium text-ink hover:border-ink/50 hover:bg-ink/5">
                  <Download className="h-4 w-4" aria-hidden /> Export profile
                </button>
                <button type="button" onClick={() => setResetOpen(true)} className="inline-flex items-center gap-2 rounded-pill border border-ink-hairline px-4 py-2 text-[13px] font-medium text-ink-muted hover:border-ember-ink/60 hover:text-ember-ink">
                  <RotateCcw className="h-4 w-4" aria-hidden /> Reset profile
                </button>
              </div>
              <button
                type="button"
                onClick={() => void exportPilotMetrics()}
                className="inline-flex items-center gap-2 rounded-pill border border-ink-hairline px-3.5 py-1.5 text-[12px] text-ink-muted hover:border-ink/50 hover:text-ink"
              >
                <Download className="h-3.5 w-3.5" aria-hidden /> Export local usage metrics (JSON)
              </button>
            </section>
          </div>
        )}
      </aside>

      <Modal open={resetOpen} onClose={() => setResetOpen(false)} label="Reset style profile">
        <div className="p-6">
          <h2 className="font-display text-2xl">Reset profile?</h2>
          <p className="mt-3 text-[13px] leading-relaxed text-ink-muted">
            This forgets every learned rule and restores the stylometry derived from your sent mail. Your mailbox connection, contacts and Sent corpus stay untouched.
          </p>
          <div className="mt-6 flex items-center justify-end gap-2.5">
            <button type="button" onClick={() => setResetOpen(false)} className="rounded-pill border border-ink-hairline px-4 py-2 text-[13px] font-medium text-ink hover:border-ink/50 hover:bg-ink/5">Cancel</button>
            <button type="button" onClick={() => void confirmReset()} disabled={resetting} className="inline-flex items-center gap-2 rounded-pill bg-ink px-5 py-2 text-[13px] font-medium text-paper hover:bg-send-hover disabled:opacity-50">
              {resetting ? <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden /> : null}
              {resetting ? 'Resetting…' : 'Reset profile'}
            </button>
          </div>
        </div>
      </Modal>
    </div>
  )
}

export default StyleProfile
