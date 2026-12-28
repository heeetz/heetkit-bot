import { useEffect, useRef, useState } from 'react'
import { type CooldownPriority, type PriorityRoleName, waitForBridge } from '../bridge'
import { commandsText } from '../i18n/commands'
import { common as commonText } from '../i18n/common'
import { useCatalog } from '../i18n/core'
import EditorDialog from './EditorDialog'
import HelpTip from './HelpTip'
import Switch from './Switch'

const ROLES: PriorityRoleName[] = ['moderator', 'vip', 'subscriber']
const MAX_INTERVAL_SECONDS = 60
const MAX_VIEWERS = 1000

interface Draft {
  roles: Record<PriorityRoleName, { enabled: boolean; seconds: string }>
  viewers: string[]
  interval: string
}

function draftFrom(roles: CooldownPriority, interval: number, viewers: string[]): Draft {
  return {
    roles: Object.fromEntries(ROLES.map((role) => [role, { enabled: roles[role].enabled, seconds: String(roles[role].cooldown_seconds) }])) as Draft['roles'],
    viewers,
    interval: String(interval),
  }
}

function addViewers(existing: string[], input: string): string[] | null {
  const names = input.split(/[\s,]+/).filter(Boolean).map((name) => name.replace(/^@/, '').toLowerCase())
  if (names.some((name) => !/^[a-z0-9_]{1,25}$/.test(name))) return null
  return [...new Set([...existing, ...names])]
}

function seconds(value: string, maximum = Infinity): number | null {
  const parsed = Number(value)
  return value.trim() === '' || !Number.isFinite(parsed) || parsed < 0 || parsed > maximum ? null : parsed
}

/** Commands page limits for roles, individual viewers and bot replies. */
export default function CommandLimitsDialog({ onClose }: { onClose: () => void }) {
  const text = useCatalog(commandsText).limits
  const common = useCatalog(commonText)
  const [baseline, setBaseline] = useState<Draft | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [viewerInput, setViewerInput] = useState('')
  const viewerField = useRef<HTMLInputElement>(null)
  const baselineCommandSet = useRef('')
  const viewers = draft ? addViewers(draft.viewers, viewerInput) : null
  const dirty = Boolean(draft && baseline && (JSON.stringify(draft) !== JSON.stringify(baseline) || viewerInput.trim()))

  useEffect(() => {
    const input = viewerField.current
    if (input === document.activeElement) input?.scrollIntoView({ block: 'nearest' })
  }, [draft?.viewers])

  useEffect(() => {
    void (async () => {
      try {
        const api = await waitForBridge()
        const [priority, interval] = await Promise.all([api.get_cooldown_priority(), api.get_reply_interval()])
        if (!priority.ok || !priority.roles || !priority.viewers) throw new Error(priority.error ?? text.loadFailed)
        if (!interval.ok || typeof interval.seconds !== 'number') throw new Error(interval.error ?? text.loadFailed)
        if (priority.command_set !== interval.command_set) throw new Error(text.loadFailed)
        const loaded = draftFrom(priority.roles, interval.seconds, priority.viewers)
        baselineCommandSet.current = priority.command_set
        setBaseline(loaded)
        setDraft(loaded)
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : text.loadFailed)
      }
    })()
  }, [text.loadFailed])

  const intervalValue = draft ? seconds(draft.interval, MAX_INTERVAL_SECONDS) : null
  const roleValues = draft ? ROLES.map((role) => seconds(draft.roles[role].seconds)) : []
  const valid = viewers !== null && viewers.length <= MAX_VIEWERS && intervalValue !== null && Number.isInteger(intervalValue) && roleValues.every((value) => value !== null)

  const updateRole = (role: PriorityRoleName, change: Partial<Draft['roles'][PriorityRoleName]>) =>
    setDraft((current) => current && { ...current, roles: { ...current.roles, [role]: { ...current.roles[role], ...change } } })

  const commitViewers = (input: string) => {
    const names = draft && addViewers(draft.viewers, input)
    if (!names || names.length > MAX_VIEWERS) {
      setViewerInput(input)
      return
    }
    setDraft((current) => current && { ...current, viewers: names })
    setViewerInput('')
  }

  const save = async () => {
    if (!draft || !baseline || !valid || !viewers) return
    setBusy(true)
    setError('')
    try {
      const api = await waitForBridge()
      if (JSON.stringify(viewers) !== JSON.stringify(baseline.viewers)) {
        const result = await api.set_priority_viewers(viewers, baseline.viewers, baselineCommandSet.current)
        if (!result.ok) throw new Error(result.error ?? text.saveFailed)
        setBaseline((current) => current && { ...current, viewers: result.viewers ?? viewers })
        setDraft((current) => current && { ...current, viewers: result.viewers ?? viewers })
        setViewerInput('')
      }
      if (JSON.stringify(draft.roles) !== JSON.stringify(baseline.roles)) {
        const roles = Object.fromEntries(ROLES.map((role, index) => [role, { enabled: draft.roles[role].enabled, cooldown_seconds: roleValues[index]! }])) as CooldownPriority
        const result = await api.set_cooldown_priority(roles, baselineCommandSet.current)
        if (!result.ok) throw new Error(result.error ?? text.saveFailed)
        setBaseline((current) => current && { ...current, roles: draft.roles })
      }
      if (draft.interval !== baseline.interval) {
        const result = await api.set_reply_interval(intervalValue!, baselineCommandSet.current)
        if (!result.ok) throw new Error(result.error ?? text.saveFailed)
        setBaseline((current) => current && { ...current, interval: draft.interval })
      }
      onClose()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : text.saveFailed)
      setBusy(false)
    }
  }

  return <EditorDialog id="command-limits" title={text.title} closeLabel={text.close} busy={busy} error={error}
    dirtyLabel={dirty ? common.unsavedChanges : undefined} onClose={onClose} className="command-limits-dialog">
    <div className="command-dialog-panels command-limits-body">
      <section aria-labelledby="command-limits-roles">
        <div className="command-limits-heading"><h3 id="command-limits-roles">{text.rolesTitle}</h3>
          <HelpTip label={text.rolesHelpLabel}><ul>{text.rolesHelp.map((tip) => <li key={tip}>{tip}</li>)}</ul></HelpTip></div>
        <div className="command-limits-roles">
          {ROLES.map((role) => <div className="command-limits-role" key={role}>
            <Switch checked={draft?.roles[role].enabled ?? false} disabled={!draft || busy}
              onCheckedChange={(enabled) => updateRole(role, { enabled })}>{text.roles[role]}</Switch>
            <span className="reply-interval-input">
              <input id={`role-cooldown-${role}`} type="number" inputMode="decimal" min={0} step={1}
                aria-label={`${text.roles[role]}: ${text.roleCooldown}`} value={draft?.roles[role].seconds ?? ''}
                disabled={!draft || busy || !draft.roles[role].enabled}
                onChange={(event) => updateRole(role, { seconds: event.target.value })} />
              <span>{text.seconds}</span>
            </span>
          </div>)}
        </div>
      </section>
      <section aria-labelledby="command-limits-viewers">
        <div className="command-limits-heading"><h3 id="command-limits-viewers">{text.viewersTitle}</h3>
          <HelpTip label={text.viewersHelpLabel}>{baselineCommandSet.current === 'unassigned' ? text.viewersUnassigned : text.viewersHelp}</HelpTip></div>
        <div className="viewer-tags">
          {draft?.viewers.map((name) => <span className="viewer-tag" key={name}>
            {name}
            <button type="button" disabled={busy || baselineCommandSet.current === 'unassigned'}
              aria-label={text.removeViewer.replace('{name}', name)}
              onClick={() => setDraft((current) => current && { ...current, viewers: current.viewers.filter((viewer) => viewer !== name) })}>×</button>
          </span>)}
          <input ref={viewerField} aria-labelledby="command-limits-viewers" value={viewerInput} autoComplete="off" spellCheck={false}
            placeholder={text.viewersPlaceholder} disabled={!draft || busy || baselineCommandSet.current === 'unassigned'}
            aria-invalid={viewerInput && viewers === null ? true : undefined}
            aria-describedby={viewerInput && viewers === null ? 'command-limits-viewers-error' : undefined}
            onChange={(event) => {
              const value = event.target.value
              if (/[\s,]$/.test(value)) commitViewers(value)
              else setViewerInput(value)
            }}
            onPaste={(event) => {
              event.preventDefault()
              const { selectionStart, selectionEnd } = event.currentTarget
              const start = selectionStart ?? viewerInput.length
              const end = selectionEnd ?? start
              commitViewers(viewerInput.slice(0, start) + event.clipboardData.getData('text') + viewerInput.slice(end))
            }}
            onKeyDown={(event) => {
              if (event.nativeEvent.isComposing) return
              if (event.key === 'Enter' || event.key === ',') {
                event.preventDefault()
                if (viewerInput.trim()) commitViewers(viewerInput)
              } else if (event.key === 'Backspace' && !viewerInput && draft?.viewers.length) {
                setDraft({ ...draft, viewers: draft.viewers.slice(0, -1) })
              }
            }} />
        </div>
        {viewerInput && viewers === null && <span id="command-limits-viewers-error" className="inline-error" role="alert">{text.viewerInvalid}</span>}
        {viewers && viewers.length > MAX_VIEWERS && <span className="inline-error" role="alert">{text.viewersLimit}</span>}
      </section>
      <section aria-labelledby="command-limits-interval">
        <div className="command-limits-heading"><h3 id="command-limits-interval">{text.replyTitle}</h3>
          <HelpTip label={text.replyHelpLabel}>{text.replyHelp}</HelpTip></div>
        <span className="reply-interval-input">
          <input id="reply-interval" type="number" inputMode="numeric" min={0} max={MAX_INTERVAL_SECONDS} step={1}
            aria-labelledby="command-limits-interval" value={draft?.interval ?? ''} disabled={!draft || busy}
            onChange={(event) => setDraft((current) => current && { ...current, interval: event.target.value })} />
          <span>{text.seconds}</span>
        </span>
      </section>
    </div>
    <div className="command-dialog-footer">
      <button className="secondary" type="button" disabled={busy} onClick={onClose}>{common.cancel}</button>
      <button className="primary" type="button" disabled={busy || !dirty || !valid} onClick={() => void save()}>
        {busy ? common.saving : common.save}
      </button>
    </div>
  </EditorDialog>
}
