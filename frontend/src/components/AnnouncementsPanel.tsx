import { useEffect, useRef, useState } from 'react'
import { type AnnouncementInfo, type AnnouncementInput, type AnnouncementsResponse, type StreamAvailability, waitForBridge } from '../bridge'
import Confirmation from './Confirmation'
import HelpTip from './HelpTip'
import { Select } from './Select'
import Switch from './Switch'
import { commandsText } from '../i18n/commands'
import { catalogFor, useCatalog, useI18n } from '../i18n/core'

interface Draft {
  id: string | null
  name: string
  enabled: boolean
  message: string
  randomMessages: string
  mode: 'single' | 'random'
  delivery: 'regular' | 'highlighted'
  interval: string
  minimum: string
  availability: StreamAvailability
}

type Labels = Record<string, string>

const availabilityValues: StreamAvailability[] = ['anytime', 'live_only', 'offline_only']

function fromSaved(item: AnnouncementInfo): Draft {
  return { id: item.id, name: item.name, enabled: item.enabled,
    message: item.messages[0] ?? '', randomMessages: item.messages.join('\n'), mode: item.message_mode,
    delivery: item.delivery_mode ?? 'regular', interval: String(item.interval_seconds),
    minimum: String(item.min_messages), availability: item.stream_availability }
}

function integer(value: string, minimum: number, maximum: number): number | null {
  const number = Number(value)
  return value.trim() && Number.isInteger(number) && number >= minimum && number <= maximum ? number : null
}

function input(draft: Draft): AnnouncementInput | null {
  const interval = integer(draft.interval, 60, 86400)
  const minimum = integer(draft.minimum, 0, 1000)
  const messages = draft.mode === 'random' ? draft.randomMessages.split(/\r?\n/).map((line) => line.trim()).filter(Boolean) : [draft.message.trim()]
  if (!draft.name.trim() || new TextEncoder().encode(draft.name.trim()).length > 80 || /[\x00-\x1f\x7f]/.test(draft.name)
    || interval === null || minimum === null || messages.length < 1 || messages.length > 30
    || messages.some((message) => !message || /[\x00-\x1f\x7f]/.test(message) || new TextEncoder().encode(message).length > 450)) return null
  return { id: draft.id, name: draft.name.trim(), enabled: draft.enabled, messages, message_mode: draft.mode,
    delivery_mode: draft.delivery, interval_seconds: interval, min_messages: minimum, stream_availability: draft.availability }
}

function savedInput(item: AnnouncementInfo): AnnouncementInput {
  return { id: item.id, name: item.name, enabled: item.enabled, messages: item.messages,
    message_mode: item.message_mode, delivery_mode: item.delivery_mode ?? 'regular', interval_seconds: item.interval_seconds,
    min_messages: item.min_messages, stream_availability: item.stream_availability }
}

function useAnnouncementText() {
  const text = useCatalog(commandsText).announcements
  const outcomeLabels: Labels = text.outcomes
  return { text, outcomeLabels }
}

function AnnouncementStatus({ item }: { item?: AnnouncementInfo }) {
  const { text, outcomeLabels } = useAnnouncementText()
  const { fmt, dateTime } = useI18n()
  const time = (value: string | null): string => value ? dateTime(value) : '—'
  const status = item?.status
  return <HelpTip label={text.statusLabel}><span className="announcement-status-details">
    <span>{fmt(text.nextRun, { value: status?.next_run_at ? time(status.next_run_at) : text.nextRunWaiting })}</span>
    <span>{fmt(text.lastSent, { value: time(status?.last_sent_at ?? null) })}</span>
    <span>{fmt(text.lastOutcome, { value: status?.last_outcome ? outcomeLabels[status.last_outcome] ?? status.last_outcome : text.noAttempts })}</span>
    <span>{fmt(text.eligible, { count: String(status?.eligible_messages ?? 0) })}</span>
    {!item && <span>{text.saveToSchedule}</span>}
  </span></HelpTip>
}

function AnnouncementOutcome({ item }: { item?: AnnouncementInfo }) {
  const { text, outcomeLabels } = useAnnouncementText()
  const { fmt } = useI18n()
  const outcome = item?.status.last_outcome
  if (!outcome || !['failed', 'not_confirmed', 'cancelled', 'skipped_stream', 'authorization_required', 'permission_denied'].includes(outcome)) return null
  return <p className={`announcement-outcome ${outcome === 'skipped_stream' ? 'muted' : 'inline-error'}`} role="status">
    {fmt(text.lastOutcome, { value: outcomeLabels[outcome] })}
  </p>
}

function AnnouncementFailure({ item }: { item?: AnnouncementInfo }) {
  const { text, outcomeLabels } = useAnnouncementText()
  const { fmt } = useI18n()
  const outcome = item?.status.last_outcome
  if (!outcome || !['failed', 'not_confirmed', 'cancelled', 'authorization_required', 'permission_denied'].includes(outcome)) return null
  return <p className="announcement-outcome inline-error" role="status">{fmt(text.lastOutcome, { value: outcomeLabels[outcome] })}</p>
}

export default function AnnouncementsPanel({ active }: { active: boolean }) {
  const { text } = useAnnouncementText()
  const { fmt, plural } = useI18n()
  const availabilityOptions = availabilityValues.map((value) => ({ value, label: text.availability[value] }))
  const availabilityInline: Labels = text.availabilityInline
  const [snapshot, setSnapshot] = useState<AnnouncementsResponse | null>(null)
  const saved = snapshot?.announcements ?? null
  const [draft, setDraft] = useState<Draft | null>(null)
  const editRevision = useRef<string | undefined>(undefined)
  const editCommandSet = useRef('')
  const baseline = useRef('')
  const revision = useRef(0)
  const writing = useRef(false)
  const [busy, setBusy] = useState(false)
  const [deleting, setDeleting] = useState<{ id: string; name: string; revision?: string; commandSet: string } | null>(null)
  const [error, setError] = useState('')
  const [loadError, setLoadError] = useState('')
  const [notice, setNotice] = useState('')
  const dirty = draft !== null && JSON.stringify(draft) !== baseline.current
  useRestartDraft('Announcements', dirty)
  const editingSet = draft ? editCommandSet.current : deleting?.commandSet

  useEffect(() => {
    if (!active) return
    let mounted = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const load = async () => {
      const started = revision.current
      try {
        if (writing.current) return
        const api = await waitForBridge()
        const result = await api.get_announcements()
        if (!mounted || started !== revision.current || writing.current) return
        if (!result.ok || !Array.isArray(result.announcements)) throw new Error(catalogFor(commandsText).announcements.loadFailed)
        if (editingSet && result.command_set !== editingSet) return
        setSnapshot(result)
        setLoadError('')
      } catch {
        if (mounted && started === revision.current) setLoadError(catalogFor(commandsText).announcements.refreshFailed)
      } finally {
        if (mounted) timer = setTimeout(() => void load(), 5000)
      }
    }
    void load()
    return () => { mounted = false; clearTimeout(timer) }
  }, [active, editingSet])

  function edit(next: Draft) {
    editRevision.current = snapshot?.revision
    editCommandSet.current = snapshot?.command_set ?? ''
    baseline.current = next.id ? JSON.stringify(next) : ''
    setDraft(next)
    setNotice('')
    setError('')
  }

  function update(patch: Partial<Draft>) {
    setDraft((current) => current ? { ...current, ...patch } : null)
    setNotice('')
  }

  async function persist(payload: AnnouncementInput[], success: string, expectedRevision: string | undefined, expectedCommandSet: string) {
    writing.current = true
    revision.current += 1
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const api = await waitForBridge()
      const result = await api.save_announcements(payload, expectedRevision, expectedCommandSet)
      if (!result.ok) throw new Error(result.error || text.saveFailed)
      // The write has committed. Until fresh IDs load, prevent a retry or a new
      // collection write based on stale rows from duplicating/removing that save.
      setDraft(null)
      setSnapshot(null)
      const refreshed = await api.get_announcements()
      if (!refreshed.ok) throw new Error(text.statusFailed)
      setSnapshot(refreshed)
      setDraft(null)
      setNotice(success)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : text.saveFailed)
    } finally {
      revision.current += 1
      writing.current = false
      setBusy(false)
    }
  }

  function save() {
    if (!draft || !saved) return
    if (draft.id && !saved.some((item) => item.id === draft.id)) {
      setError(text.removed)
      return
    }
    const entry = input(draft)
    if (!entry) {
      setError(text.invalid)
      return
    }
    const payload = saved.map((item) => item.id === draft.id ? entry : savedInput(item))
    if (!draft.id) payload.push(entry)
    void persist(payload, text.saved, editRevision.current, editCommandSet.current)
  }

  const current = saved?.find((item) => item.id === draft?.id)
  const prefix = 'announcement-editor'
  const editor = draft && <article className="command-card announcement-card announcement-editing">
    <AnnouncementFailure item={current} />
    <fieldset disabled={busy} id={prefix} className="announcement-editor" aria-label={text.settings}>
      <div className="announcement-controls">
        <div className="announcement-name-row">
          <div className="form-field"><label className="announcement-field-label" htmlFor={`${prefix}-name`}>{text.name}</label><input id={`${prefix}-name`} aria-label={text.name} placeholder={text.namePlaceholder} maxLength={80} value={draft.name} onChange={(event) => update({ name: event.target.value })} /></div>
          <Switch className="announcement-enable" checked={draft.enabled} ariaLabel={text.enable} onCheckedChange={(enabled) => update({ enabled })}>{draft.enabled ? text.enabled : text.disabled}</Switch>
        </div>
        <div className="form-field"><label className="announcement-field-label" htmlFor={`${prefix}-interval`}>{text.interval}</label><span className="announcement-number-control"><span>{text.every}</span><input id={`${prefix}-interval`} aria-label={text.interval} type="number" min={60} max={86400} step={1} value={draft.interval} aria-invalid={integer(draft.interval, 60, 86400) === null} onChange={(event) => update({ interval: event.target.value })} /><span>{text.secondsUnit}</span></span></div>
        <div className="form-field"><label className="announcement-field-label" htmlFor={`${prefix}-minimum`}>{text.minimum}</label><span className="announcement-number-control"><span>{text.atLeast}</span><input id={`${prefix}-minimum`} aria-label={text.minimum} type="number" min={0} max={1000} step={1} value={draft.minimum} aria-invalid={integer(draft.minimum, 0, 1000) === null} onChange={(event) => update({ minimum: event.target.value })} /><span>{text.messagesUnit}</span></span></div>
        <div className="form-field"><label className="announcement-field-label" htmlFor={`${prefix}-availability`}>{text.availabilityLabel}</label><Select id={`${prefix}-availability`} aria-label={text.availabilityLabel} value={draft.availability} onChange={(availability) => update({ availability: availability as StreamAvailability })} options={availabilityOptions} /></div>
        <div className="form-field"><label className="announcement-field-label" htmlFor={`${prefix}-mode`}>{text.selection}</label><Select id={`${prefix}-mode`} aria-label={text.selection} value={draft.mode} onChange={(mode) => update({ mode: mode as Draft['mode'] })} options={[{ value: 'single', label: text.singleMessage }, { value: 'random', label: text.randomMessage }]} /></div>
        <div className="form-field"><label className="announcement-field-label" htmlFor={`${prefix}-delivery`}>{text.type}</label><Select id={`${prefix}-delivery`} aria-label={text.type} value={draft.delivery} onChange={(delivery) => update({ delivery: delivery as Draft['delivery'] })} options={[{ value: 'highlighted', label: text.highlighted }, { value: 'regular', label: text.regular }]} /></div>
      </div>
      <div className="form-field announcement-message">
        <label className="announcement-field-label" htmlFor={`${prefix}-message`}>{draft.mode === 'random' ? text.randomMessages : text.message}</label>
        <textarea id={`${prefix}-message`} aria-label={draft.mode === 'random' ? text.randomMessages : text.message} placeholder={draft.mode === 'random' ? text.onePerLine : text.writeAnnouncement} rows={draft.mode === 'random' ? 3 : 2} value={draft.mode === 'random' ? draft.randomMessages : draft.message} onChange={(event) => update(draft.mode === 'random' ? { randomMessages: event.target.value } : { message: event.target.value })} />
      </div>
      <div className="row-actions announcement-actions">
        <div className="announcement-save-buttons">
          <button className="secondary" disabled={busy} onClick={() => { setDraft(null); setError(''); setNotice('') }}>{text.cancel}</button>
          <button className="primary" disabled={busy || !dirty} onClick={save}>{text.save}</button>
        </div>
      </div>
    </fieldset>
  </article>

  return <section className="card command-editor-card announcements-panel" id="announcements" aria-busy={busy}>
    <div className="section-heading">
      <div><h2>{text.title}</h2>{!draft && <p className="section-copy">{text.intro}</p>}</div>
      {!draft && <button className="primary" disabled={!saved || busy || saved.length >= 50} onClick={() => edit({
        id: null, name: '', enabled: true, message: '', randomMessages: '', mode: 'single', delivery: 'highlighted',
        interval: '900', minimum: '0', availability: 'anytime',
      })}>{text.new}</button>}
    </div>
    {error && <p className="inline-error" role="alert">{error}</p>}
    {loadError && <p className="inline-error" role="alert">{loadError}</p>}
    {notice && <p role="status">{notice}</p>}
    {saved === null ? <p className="muted">{text.loading}</p> : <>
      {saved.length === 0 && !draft && <p className="empty-state-inline">{text.empty}</p>}
      {(saved.length > 0 || draft) && <div className="announcement-collection custom-command-list">
        {draft && (!draft.id || !current) && editor}
        {saved.length > 0 && <div className="announcement-table" role="table" aria-label={text.table}>
          <div className="announcement-table-header" role="row">
            <span role="columnheader">{text.columnEnabled}</span><span role="columnheader">{text.columnName}</span>
            <span role="columnheader">{text.columnType}</span><span role="columnheader">{text.columnSchedule}</span>
            <span role="columnheader">{text.columnMessage}</span><span role="columnheader"><span className="visually-hidden">{text.columnActions}</span></span>
          </div>
          {saved.map((item) => item.id === draft?.id ? <div key={item.id}>{editor}</div> : <article className="announcement-row" role="row" key={item.id}>
            <div className="announcement-cell announcement-enabled" role="cell" data-label={text.columnEnabled}>
              <Switch checked={item.enabled} disabled={busy || Boolean(draft)} ariaLabel={fmt(text.enableNamed, { name: item.name })}
                onCheckedChange={(enabled) => void persist(saved.map((entry) => ({ ...savedInput(entry), ...(entry.id === item.id ? { enabled } : {}) })), fmt(enabled ? text.namedEnabled : text.namedDisabled, { name: item.name }), snapshot?.revision, snapshot?.command_set ?? '')}>
                <span className="visually-hidden">{item.enabled ? text.enabled : text.disabled}</span>
              </Switch>
            </div>
            <div className="announcement-cell announcement-name" role="rowheader" data-label={text.columnName}><strong>{item.name}</strong></div>
            <div className="announcement-cell announcement-type" role="cell" data-label={text.columnType}><span className="mini-badge">{item.delivery_mode === 'highlighted' ? text.highlighted : text.regular}</span></div>
            <div className="announcement-cell announcement-schedule" role="cell" data-label={text.columnSchedule}>
              <span>{fmt(text.intervalValue, { seconds: String(item.interval_seconds) })}</span>
              <small className="muted">{item.min_messages > 0 ? plural(text.minimumValue, item.min_messages, { count: String(item.min_messages) }) : ''}{availabilityInline[item.stream_availability] ?? item.stream_availability.replace('_', ' ')}{item.message_mode === 'random' ? fmt(text.randomCount, { count: String(item.messages.length) }) : ''}</small>
              <AnnouncementStatus item={item} />
            </div>
            <div className="announcement-cell announcement-message-preview" role="cell" data-label={text.columnMessage}>
              <span className="custom-command-response">{item.messages[0]}</span>
              {item.messages.length > 1 && <small className="muted">{fmt(text.more, { count: String(item.messages.length - 1) })}</small>}
              <AnnouncementOutcome item={item} />
            </div>
            <div className="announcement-cell announcement-actions" role="cell" data-label={text.actions}>
              <div className="row-actions">
                <button className="secondary" disabled={busy || Boolean(draft)} onClick={() => edit(fromSaved(item))}>{text.edit}</button>
                <button className="ghost destructive" disabled={busy || Boolean(draft)} onClick={() => setDeleting({ id: item.id, name: item.name, revision: snapshot?.revision, commandSet: snapshot?.command_set ?? '' })}>{text.delete}</button>
              </div>
            </div>
          </article>)}
        </div>}
      </div>}
    </>}
    {deleting && <Confirmation title={fmt(text.deleteTitle, { name: deleting.name })} description={text.deleteDescription} confirmLabel={text.delete} danger
      onCancel={() => setDeleting(null)} onConfirm={() => {
        setDeleting(null)
        if (saved) void persist(saved.filter((item) => item.id !== deleting.id).map(savedInput), fmt(text.deleted, { name: deleting.name }), deleting.revision, deleting.commandSet)
      }} />}
  </section>
}
import { useRestartDraft } from '../desktopRestart'
