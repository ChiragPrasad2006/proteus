import { useId, useState } from 'react'
import { flushSync } from 'react-dom'

export const GMAIL_PASSWORD_LENGTH = 16

export function GmailAppPasswordField({ value, onChange, className, disabled }: {
  value: string
  onChange: (password: string) => void
  className: string
  disabled: boolean
}) {
  const id = useId()
  const [tooLong, setTooLong] = useState(false)
  const [shortPaste, setShortPaste] = useState(false)

  function normalize(raw: string) {
    // Native maxlength would truncate grouped autofill before we remove separators.
    return raw.replace(/[\s\p{Cf}]/gu, '')
  }

  function change(clean: string) {
    setTooLong(clean.length > GMAIL_PASSWORD_LENGTH)
    // Never submit a silently truncated credential.
    onChange(clean.length > GMAIL_PASSWORD_LENGTH ? '' : clean)
  }

  return (
    <>
      <label htmlFor={id} className="mt-3 flex justify-between font-mono text-[12px] uppercase tracking-wider text-ink-muted">
        16-character App Password
        <span id={id + '-count'} aria-live="polite">{value.length}/{GMAIL_PASSWORD_LENGTH}</span>
      </label>
      <input
        id={id}
        required
        disabled={disabled}
        type="password"
        autoComplete="off"
        autoCapitalize="none"
        spellCheck={false}
        value={value}
        aria-describedby={shortPaste ? id + '-count ' + id + '-paste-feedback' : id + '-count'}
        onChange={(event) => {
          setShortPaste(false)
          change(normalize(event.currentTarget.value))
        }}
        onPaste={(event) => {
          event.preventDefault()
          const pasted = normalize(event.clipboardData.getData('text/plain'))
          if (!pasted) return

          const field = event.currentTarget
          const replacesValue = pasted.length >= GMAIL_PASSWORD_LENGTH
          const start = replacesValue ? 0 : field.selectionStart ?? value.length
          const end = replacesValue ? value.length : field.selectionEnd ?? value.length
          const next = value.slice(0, start) + pasted + value.slice(end)
          flushSync(() => {
            setShortPaste(next.length < GMAIL_PASSWORD_LENGTH)
            change(next)
          })
          field.setSelectionRange(start + pasted.length, start + pasted.length)
        }}
        onBeforeInput={(event) => {
          const field = event.currentTarget
          if (value.length === GMAIL_PASSWORD_LENGTH && field.selectionStart === field.selectionEnd) event.preventDefault()
        }}
        className={className}
        placeholder="xxxx xxxx xxxx xxxx"
      />
      {shortPaste && (
        <p id={id + '-paste-feedback'} className="mt-2 text-sm text-ember-ink">
          {value.length} of {GMAIL_PASSWORD_LENGTH} characters entered. Copy all {GMAIL_PASSWORD_LENGTH} characters from Google or type the missing characters.
        </p>
      )}
      {tooLong && <p role="alert" className="mt-2 text-sm text-ember-ink">Too many characters. Paste only the 16-character app password. Spaces are fine.</p>}
    </>
  )
}
