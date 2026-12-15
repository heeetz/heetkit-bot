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

interface Draft {
  roles: Record<PriorityRoleName, { enabled: boolean; seconds: string }>
  interval: string
}

function draftFrom(roles: CooldownPriority, interval: number): Draft {
  return {
    roles: Object.fromEntries(ROLES.map((role) => [role, { enabled: roles[role].enabled, seconds: String(roles[role].cooldown_seconds) }])) as Draft['roles'],
    interval: String(interval),
  }
}

function seconds(value: string, maximum = Infinity): number | null {
  const parsed = Number(value)
  return value.trim() === '' || !Number.isFinite(parsed) || parsed < 0 || parsed > maximum ? null : parsed
}

/** Commands page limits: roles that skip cooldowns, and the pause between bot messages. */
export default function CommandLimitsDialog({ onClose }: { onClose: () => void }) {
  const text = useCatalog(commandsText).limits
  const common = useCatalog(commonText)
  const [baseline, setBaseline] = useState<Draft | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const baselineCommandSet = useRef('')
  const dirty = Boolean(draft && baseline && JSON.stringify(draft) !== JSON.stringify(baseline))

  useEffect(() => {
    void (async () => {
      try {
        const api = await waitForBridge()
        const [priority, interval] = await Promise.all([api.get_cooldown_priority(), api.get_reply_interval()])
        if (!priority.ok || !priority.roles) throw new Error(priority.error ?? text.loadFailed)
        if (!interval.ok || typeof interval.seconds !== 'number') throw new Error(interval.error ?? text.loadFailed)
        if (priority.command_set !== interval.command_set) throw new Error(text.loadFailed)
        const loaded = draftFrom(priority.roles, interval.seconds)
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
  const valid = intervalValue !== null && Number.isInteger(intervalValue) && roleValues.every((value) => value !== null)

  const updateRole = (role: PriorityRoleName, change: Partial<Draft['roles'][PriorityRoleName]>) =>
    setDraft((current) => current && { ...current, roles: { ...current.roles, [role]: { ...current.roles[role], ...change } } })

  const save = async () => {
    if (!draft || !baseline || !valid) return
    setBusy(true)
    setError('')
    try {
      const api = await waitForBridge()
      if (JSON.stringify(draft.roles) !== JSON.stringify(baseline.roles)) {
        const roles = Object.fromEntries(ROLES.map((role, index) => [role, { enabled: draft.roles[role].enabled, cooldown_seconds: roleValues[index]! }])) as CooldownPriority
        const result = await api.set_cooldown_priority(roles, baselineCommandSet.current)
        if (!result.ok) throw new Error(result.error ?? text.saveFailed)
      }
      if (draft.interval !== baseline.interval) {
        const result = await api.set_reply_interval(intervalValue!, baselineCommandSet.current)
        if (!result.ok) throw new Error(result.error ?? text.saveFailed)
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
