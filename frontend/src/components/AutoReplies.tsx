import { useEffect, useRef, useState } from 'react'
import { type AutoReplyResponse, type AutoReplySettings, waitForBridge } from '../bridge'
import { aiText } from '../i18n/ai'
import { useCatalog, useI18n } from '../i18n/core'
import Accordion from './Accordion'
import AIBehaviorSection from './AIBehaviorSection'
import { useCommandSetLabel } from './CommandSetControls'
import HelpTip from './HelpTip'
import { Select } from './Select'
import Switch from './Switch'

const switches = ['mentions', 'replies', 'keywords_enabled', 'random_enabled'] as const
const presets = {
  rare: { channel_cooldown_seconds: 60, max_replies: 2, period_seconds: 300, viewer_cooldown_seconds: 180 },
  normal: { channel_cooldown_seconds: 20, max_replies: 3, period_seconds: 120, viewer_cooldown_seconds: 60 },
  often: { channel_cooldown_seconds: 10, max_replies: 6, period_seconds: 120, viewer_cooldown_seconds: 30 },
}
const frequencyFields = Object.keys(presets.normal) as (keyof typeof presets.normal)[]
const limits = {
  chance_percent: [0, 100],
  context_messages: [0, 20],
  channel_cooldown_seconds: [5, 3600],
  max_replies: [1, 30],
  period_seconds: [30, 3600],
  viewer_cooldown_seconds: [5, 3600],
}

export default function AutoReplies({ commandSet }: { commandSet?: string }) {
  const text = useCatalog(aiText).autoReplies
  const setLabel = useCommandSetLabel()
  const { fmt } = useI18n()
  const [data, setData] = useState<AutoReplyResponse>()
  const [frequency, setFrequency] = useState('custom')
  const [error, setError] = useState('')
  const saved = useRef<AutoReplySettings | undefined>(undefined)
  const queue = useRef(Promise.resolve())
  const [editing, setEditing] = useState(false)
  const [pending, setPending] = useState(0)
  const [conflict, setConflict] = useState(false)

  useEffect(() => {
    if (data && (editing || pending || conflict || !commandSet || data.command_set === commandSet)) return
    let active = true
    void (async () => {
      try {
        const result = await (await waitForBridge()).get_auto_replies()
        if (!result.ok) throw new Error(result.error ?? text.loadFailed)
        if (active) {
          saved.current = result.settings
          setFrequency(Object.entries(presets).find(([, preset]) =>
            frequencyFields.every((key) => result.settings[key] === preset[key]))?.[0] ?? 'custom')
          setData(result)
        }
      } catch (reason) {
        if (active) setError(reason instanceof Error ? reason.message : text.loadFailed)
      }
    })()
    return () => { active = false }
  }, [text.loadFailed, commandSet, editing, pending, conflict])

  // A field can blur just before a switch changes. Merge each edit into the last successful save.
  const save = (patch: Partial<AutoReplySettings>, preset?: string) => {
    if (!data) return
    setPending((count) => count + 1)
    queue.current = queue.current.then(async () => {
      try {
        const result = await (await waitForBridge()).save_auto_replies({ ...saved.current!, ...patch }, data.command_set)
        setConflict(result.error_code === 'management.command_set_changed')
        if (!result.ok) throw new Error(result.error ?? text.saveFailed)
        saved.current = result.settings
        setData(result)
        if (preset) setFrequency(preset)
        setError('')
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : text.saveFailed)
      } finally {
        setPending((count) => count - 1)
      }
    })
  }

  const settings = data?.settings
  const chooseFrequency = (value: string) => {
    if (value === 'custom') {
      setFrequency(value)
      document.getElementById('auto-reply-advanced')?.dispatchEvent(new CustomEvent('accordion:open'))
    } else save(presets[value as keyof typeof presets], value)
  }
  const toggle = (key: typeof switches[number] | 'web_search') => settings && <div className="ai-field-label" key={key}>
    <Switch checked={settings[key]} onCheckedChange={(checked) => save({ [key]: checked })}>{text.labels[key]}</Switch>
    <HelpTip label={text.labels[key]}>{text.help[key]}</HelpTip>
  </div>
  const label = (key: keyof AutoReplySettings | 'frequency') => <span className="ai-field-label">
    <label htmlFor={"auto-reply-" + key}>{text.labels[key]}</label>
    <HelpTip label={text.labels[key]}>{text.help[key]}</HelpTip>
  </span>
  const number = (key: keyof typeof limits) => <div className="form-field" key={key}>
    {label(key)}
    <input type="number" id={"auto-reply-" + key} min={limits[key][0]} max={limits[key][1]} required
      defaultValue={settings?.[key]} onKeyDown={(event) => {
        if (event.key === 'Enter') event.currentTarget.blur()
      }} onChange={() => setEditing(true)} onBlur={({ currentTarget: input }) => {
        setEditing(false)
        if (!input.validity.valid) {
          setError(fmt(text.range, { min: limits[key][0], max: limits[key][1] }))
          input.value = String(settings?.[key])
        } else if (input.valueAsNumber !== settings?.[key]) save({ [key]: input.valueAsNumber })
      }} />
  </div>
  const list = (key: 'keywords' | 'ignored_logins') => {
    // Keywords may contain commas, so they stay one per line; logins never do.
    const separator = key === 'keywords' ? '\n' : ','
    const commit = ({ currentTarget }: { currentTarget: HTMLTextAreaElement | HTMLInputElement }) => {
      setEditing(false)
      const values = currentTarget.value.split(separator).map((line) => line.trim()).filter(Boolean)
      if (values.join(separator) !== settings?.[key].join(separator)) save({ [key]: values })
    }
    return <div className="form-field">
      {label(key)}
      {key === 'keywords'
        ? <textarea id={"auto-reply-" + key} rows={3} defaultValue={settings?.[key].join('\n')} onChange={() => setEditing(true)} onBlur={commit} />
        : <input id={"auto-reply-" + key} defaultValue={settings?.[key].join(', ')} onChange={() => setEditing(true)} onBlur={commit}
          onKeyDown={(event) => { if (event.key === 'Enter') event.currentTarget.blur() }} />}
    </div>
  }

  return <AIBehaviorSection key={data?.command_set} id="ai-auto-replies" title={text.title} helpLabel={text.title} description={text.description}
    badges={data && <p className="muted">{setLabel.name({ key: data.command_set, name: data.name, saved: true })}</p>}
    footer={error && <p className="inline-error" role="alert">{error}</p>}>
    {settings && <>
      <p className="setting-effect">{text.cost}</p>
      <div className="auto-reply-fields">
        {switches.map(toggle)}
      </div>
      {settings.keywords_enabled && list('keywords')}
      <div className="auto-reply-fields">
        {settings.random_enabled && <>
          {number('chance_percent')}
          <div className="form-field">
            {label('random_mode')}
            <Select id="auto-reply-random_mode" value={settings.random_mode}
              onChange={(value) => save({ random_mode: value as AutoReplySettings['random_mode'] })}
              options={Object.entries(text.randomMode).map(([value, label]) => ({ value, label }))} />
          </div>
        </>}
        <div className="form-field">
          {label('frequency')}
          <Select id="auto-reply-frequency" value={frequency} onChange={chooseFrequency}
            options={Object.entries(text.frequency).map(([value, label]) => ({ value, label }))} />
        </div>
      </div>
      <Accordion id="auto-reply-advanced" title={text.advanced}>
        {frequency === 'custom' && <div className="auto-reply-fields">{frequencyFields.map(number)}</div>}
        {toggle('web_search')}
        <div className="auto-reply-fields">
          {number('context_messages')}
          {list('ignored_logins')}
        </div>
      </Accordion>
    </>}
  </AIBehaviorSection>
}
