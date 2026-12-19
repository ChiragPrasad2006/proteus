import { GmailAppPasswordField, GMAIL_PASSWORD_LENGTH } from '@/components/auth/GmailAppPasswordField'
import { AlertCircle, Check, Copy, Lock, Loader2, Shield, Upload } from 'lucide-react'
import { useState, type FormEvent } from 'react'
import { ApiError, api } from '@/lib/api'
import { OutlookSetupPanel, ProviderPillBar, ZohoSetupPanel, type MailboxProviderTab } from '@/components/auth/ProviderSetupPanels'
import { startGoogleSignIn } from '@/lib/googleAuth'
import type { Account } from '@/types'

function toProviderTab(raw?: string): MailboxProviderTab {
  if (raw === 'outlook' || raw === 'zoho') return raw
  return 'gmail'
}

export function MailboxSetupGate({ notice, account, onConnected, onAccountCreated }: {
  notice?: string | null
  account: Account | null
  onConnected: (account: Account) => void
  onAccountCreated: (account: Account) => void
}) {
  const [provider, setProvider] = useState<MailboxProviderTab>(() => toProviderTab(account?.provider))
  const [syncedAccountKey, setSyncedAccountKey] = useState<string | null>(account ? `${account.id}:${account.provider}` : null)
  const currentKey = account ? `${account.id}:${account.provider}` : null
  if (currentKey !== syncedAccountKey) {
    setSyncedAccountKey(currentKey)
    if (account) setProvider(toProviderTab(account.provider))
  }
  const [tab, setTab] = useState<'app-password' | 'oauth'>('app-password')
  const [password, setPassword] = useState('')
  const [email, setEmail] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [credentialsJson, setCredentialsJson] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [copiedRedirectUri, setCopiedRedirectUri] = useState(false)
  const redirectUri = 'http://127.0.0.1:8000/api/auth/google/callback'

  const connect = async (event: FormEvent) => {
    event.preventDefault()
    if (!account || busy || password.length !== GMAIL_PASSWORD_LENGTH) return
    setBusy(true)
    setError('')
    try {
      const result = await api.connectAppPassword(password, account.id)
      onConnected(result.account)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Mailbox verification failed.')
    } finally {
      setBusy(false)
    }
  }

  const signInWithEmail = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const created = await api.identityLogin({
        email: email.trim(),
        display_name: displayName.trim() || email.trim().split('@')[0] || 'Proteus user',
      })
      onAccountCreated(created)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not create the account.')
    } finally {
      setBusy(false)
    }
  }

  const startOAuth = async () => {
    setBusy(true)
    setError('')
    try {
      const result = await api.googleAuthStart(account?.id)
      window.location.assign(result.auth_url)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start Google sign-in.')
      setBusy(false)
    }
  }

  const uploadCredentials = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      await api.googleAuthUploadCredentials(credentialsJson)
      await startOAuth()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save Google credentials.')
      setBusy(false)
    }
  }

  const copyRedirectUri = async () => {
    try {
      await navigator.clipboard.writeText(redirectUri)
      setCopiedRedirectUri(true)
      window.setTimeout(() => setCopiedRedirectUri(false), 1800)
    } catch {
      setError('Could not copy the redirect URI. Select and copy it manually.')
    }
  }

  return (
    <main className="flex flex-1 items-center justify-center overflow-y-auto bg-cobalt-deep p-6">
      <section className="w-full max-w-xl rounded-[2px] border border-ink/15 bg-paper p-7 text-ink">
        <Lock className="mb-4 h-6 w-6 text-ember-ink" />
        <p className="font-mono text-[12px] uppercase tracking-[0.18em] text-ink-muted">Mandatory mailbox unlock</p>
        <h2 className="mt-2 font-display text-3xl">{account ? `Unlock ${account.email}` : 'Connect an account first'}</h2>
        {notice && <p role="alert" className="mt-3 text-sm text-ember-ink">{notice}</p>}
        {account ? (
          <>
            <p className="mt-3 text-sm leading-relaxed text-ink/70">Your mailbox connection is required before drafting or sending.</p>
            <ProviderPillBar provider={provider} onChange={setProvider} />
            {provider === 'outlook' ? (
              <OutlookSetupPanel accountId={account.id} />
            ) : provider === 'zoho' ? (
              <ZohoSetupPanel initialEmail={account.email} initialName={account.name} accountId={account.id} onConnected={onConnected} />
            ) : (
              <>
                <div className="mt-5 flex gap-1 border-b border-ink/15">
              <button type="button" onClick={() => setTab('app-password')} className={`flex-1 border-b-2 px-3 py-3 font-mono text-[12px] uppercase tracking-wider transition-colors ${tab === 'app-password' ? 'border-ember-ink text-ember-ink font-semibold' : 'border-transparent text-ink-muted hover:text-ink'}`}>Gmail App Password</button>
              <button type="button" onClick={() => setTab('oauth')} className={`flex-1 border-b-2 px-3 py-3 font-mono text-[12px] uppercase tracking-wider transition-colors ${tab === 'oauth' ? 'border-ember-ink text-ember-ink font-semibold' : 'border-transparent text-ink-muted hover:text-ink'}`}><Shield className="mr-1 inline h-3.5 w-3.5" />Google OAuth</button>
            </div>
            {tab === 'app-password' ? (
              <form onSubmit={connect} className="mt-4">
                <div className="mb-3 flex items-center justify-between">
                  <span className="font-mono text-[12px] uppercase tracking-wider text-ink-muted">Gmail · App Password (Recommended)</span>
                  <span className="font-mono text-[12px] text-ink-faint">~2 min</span>
                </div>
                <ol className="space-y-2.5 text-[12px] leading-relaxed text-ink/80">
                  <li>
                    <span className="mr-2 font-mono text-[12px] text-ember-ink">01</span>
                    Open{' '}
                    <a
                      href="https://myaccount.google.com/signinoptions/two-step-verification"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="font-medium text-ember-ink underline underline-offset-2"
                    >
                      Google 2-Step Verification ↗
                    </a>{' '}
                    and confirm it is <strong>ON</strong>.
                  </li>
                  <li>
                    <span className="mr-2 font-mono text-[12px] text-ember-ink">02</span>
                    Open{' '}
                    <a
                      href="https://myaccount.google.com/apppasswords"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="font-medium text-ember-ink underline underline-offset-2"
                    >
                      Google App Passwords ↗
                    </a>{' '}
                    (direct link).
                  </li>
                  <li>
                    <span className="mr-2 font-mono text-[12px] text-ember-ink">03</span>
                    Type <strong>Proteus</strong> in <em>App name</em> → click <strong>Create</strong>.
                  </li>
                  <li>
                    <span className="mr-2 font-mono text-[12px] text-ember-ink">04</span>
                    Copy the 16-letter code shown in the yellow box, paste it below, and click{' '}
                    <strong>Verify &amp; Unlock Workspace</strong>.
                  </li>
                </ol>
                <div className="mt-4 font-mono text-[12px] text-ink/65">IMAP: imap.gmail.com:993 · SMTP: smtp.gmail.com:465</div>
                <GmailAppPasswordField
                  value={password}
                  disabled={busy}
                  onChange={(value) => { setPassword(value); setError('') }}
                  className="mt-2 w-full rounded-[2px] border border-ink/20 bg-white/35 px-3 py-2 text-ink focus:border-ink/50 focus:outline-none"
                />
                {error ? (
                  <div role="alert" className="mt-3 flex items-start gap-2 rounded-[2px] border border-ember-ink/50 bg-ember-ink/10 p-3 text-[12.5px] leading-relaxed text-ember-ink">
                    <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                    <span>{error}</span>
                  </div>
                ) : null}
                <button disabled={busy || password.length !== GMAIL_PASSWORD_LENGTH} className="mt-5 inline-flex items-center gap-2 rounded-pill bg-ink px-5 py-2.5 text-sm font-medium text-paper disabled:opacity-50 hover:bg-ink/90">{busy ? <Loader2 className="h-4 w-4 animate-spin" /> : null}{busy ? 'Verifying…' : 'Verify & Unlock Workspace'}</button>
              </form>
            ) : (
              <form onSubmit={uploadCredentials} className="mt-4">
                <div className="mb-3 flex items-center justify-between">
                  <span className="font-mono text-[12px] uppercase tracking-wider text-ink-muted">Gmail · Google OAuth (Advanced)</span>
                  <span className="font-mono text-[12px] text-ink-faint">~5 min</span>
                </div>
                <ol className="space-y-2.5 text-[12px] leading-relaxed text-ink/80">
                  <li>
                    <span className="mr-2 font-mono text-[12px] text-ember-ink">01</span>
                    Open{' '}
                    <a
                      href="https://console.cloud.google.com/apis/library/gmail.googleapis.com"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="font-medium text-ember-ink underline underline-offset-2"
                    >
                      Enable Gmail API ↗
                    </a>{' '}
                    → select/create a project → click <strong>Enable</strong>.
                  </li>
                  <li>
                    <span className="mr-2 font-mono text-[12px] text-ember-ink">02</span>
                    Open{' '}
                    <a
                      href="https://console.cloud.google.com/auth/overview"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="font-medium text-ember-ink underline underline-offset-2"
                    >
                      Google Auth Platform → Overview ↗
                    </a>{' '}
                    → click <strong>Get Started</strong> → App name: <strong>Proteus</strong>, Audience: <strong>External</strong> →{' '}
                    <strong>Create</strong>.
                  </li>
                  <li>
                    <span className="mr-2 font-mono text-[12px] text-ember-ink">03</span>
                    Open{' '}
                    <a
                      href="https://console.cloud.google.com/auth/audience"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="font-medium text-ember-ink underline underline-offset-2"
                    >
                      Audience → Test Users ↗
                    </a>{' '}
                    → click <strong>+ Add users</strong> → add <strong>{account.email}</strong> → <strong>Save</strong>.
                    <span className="mt-1 block">If Google shows 403 access_denied while the app is in Testing, check that this address is a test user in the same project as your uploaded client.</span>
                  </li>
                  <li>
                    <span className="mr-2 font-mono text-[12px] text-ember-ink">04</span>
                    Open{' '}
                    <a
                      href="https://console.cloud.google.com/auth/clients/create"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="font-medium text-ember-ink underline underline-offset-2"
                    >
                      Create OAuth Client ↗
                    </a>{' '}
                    → pick <strong>Web application</strong>, add Authorized redirect URI:
                    <div className="mt-2 flex items-center gap-2 rounded-[2px] border border-ink/15 bg-white/40 p-2">
                      <code className="min-w-0 flex-1 break-all font-mono text-[12px] text-ink/85">{redirectUri}</code>
                      <button
                        type="button"
                        onClick={() => void copyRedirectUri()}
                        className="inline-flex shrink-0 items-center gap-1 rounded-[2px] border border-ink/20 px-2 py-1 font-mono text-[12px] uppercase tracking-wider text-ink/75 transition-colors hover:border-ink/50 hover:text-ink focus-visible:outline-none"
                        aria-label="Copy redirect URI"
                      >
                        {copiedRedirectUri ? <Check className="h-3 w-3 text-foam-ink" /> : <Copy className="h-3 w-3" />}
                        {copiedRedirectUri ? 'Copied' : 'Copy'}
                      </button>
                    </div>
                    <span className="mt-1.5 block">
                      Click <strong>Create</strong> → click <strong>Download JSON</strong> <em>immediately</em> (Google hides the secret afterward) and upload below.
                    </span>
                  </li>
                </ol>
                <label className="relative mt-5 flex cursor-pointer items-center justify-center gap-2 rounded-[2px] border border-dashed border-ink/25 p-6 font-mono text-[12px] text-ink/65 hover:border-ink/40">
                  <Upload className="h-5 w-5" />{credentialsJson ? 'File selected ✓' : 'Choose or drop client_secret.json'}
                  <input type="file" accept=".json" className="absolute inset-0 cursor-pointer opacity-0" onChange={(event) => { const file = event.target.files?.[0]; if (!file) return; const reader = new FileReader(); reader.onload = () => setCredentialsJson(String(reader.result ?? '')); reader.readAsText(file) }} />
                </label>
                {error ? (
                  <div role="alert" className="mt-3 flex items-start gap-2 rounded-[2px] border border-ember-ink/50 bg-ember-ink/10 p-3 text-[12.5px] leading-relaxed text-ember-ink">
                    <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                    <span>{error}</span>
                  </div>
                ) : null}
                <button type="submit" disabled={busy || !credentialsJson} className="mt-5 inline-flex items-center gap-2 rounded-pill bg-ink px-5 py-2.5 text-sm font-medium text-paper disabled:opacity-50 hover:bg-ink/90">{busy ? <Loader2 className="h-4 w-4 animate-spin" /> : null}{busy ? 'Saving…' : 'Save & Sign In with Google'}</button>
              </form>
            )}
              </>
            )}
          </>
        ) : (
          <div className="mt-5 space-y-5">
            <button
              type="button"
              onClick={async () => {
                setBusy(true)
                setError('')
                try {
                  if (!(await startGoogleSignIn())) {
                    setError('Google OAuth is not configured on this machine yet. Sign in with email below.')
                  }
                } catch (err) {
                  setError(
                    err instanceof ApiError && err.status === 0
                      ? 'Cannot reach Proteus backend on 127.0.0.1:8000 — start Proteus.exe'
                      : (err instanceof Error ? err.message : 'Could not start Google sign-in.')
                  )
                } finally {
                  setBusy(false)
                }
              }}
              disabled={busy}
              className="inline-flex w-full items-center justify-center gap-2 rounded-pill bg-ink px-5 py-3 text-sm font-medium text-paper hover:bg-ink/90 disabled:opacity-50"
            >
              {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : null}Sign in with Google
            </button>
            <div className="border-t border-ink/15 pt-5">
              <p className="font-mono text-[12px] uppercase tracking-wider text-ink-muted">Email & Name quick sign-in</p>
              <form onSubmit={signInWithEmail} className="mt-3 grid gap-3 sm:grid-cols-2">
                <input required type="email" placeholder="Email address" value={email} onChange={(event) => setEmail(event.target.value)} className="rounded-[2px] border border-ink/20 bg-white/35 px-3 py-2 text-sm text-ink focus:outline-none" />
                <input required placeholder="Display name" value={displayName} onChange={(event) => setDisplayName(event.target.value)} className="rounded-[2px] border border-ink/20 bg-white/35 px-3 py-2 text-sm text-ink focus:outline-none" />
                <button type="submit" disabled={busy} className="rounded-pill border border-ink/25 px-4 py-2 text-sm font-medium text-ink hover:border-ink/50 sm:col-span-2">Continue to Mailbox Unlock →</button>
              </form>
              {error ? <p className="mt-3 text-sm text-ember-ink">{error}</p> : null}
            </div>
          </div>
        )}
      </section>
    </main>
  )
}
