import { useEffect, useRef, useState } from 'react'
import { type AutoReplyResponse, type AutoReplySettings, waitForBridge } from '../bridge'
import { aiText } from '../i18n/ai'
import { useCatalog, useI18n } from '../i18n/core'
import Accordion from './Accordion'
import AIBehaviorSection from './AIBehaviorSection'
import { useCommandSetLabel } from './CommandSetControls'
import HelpTip from './HelpTip'
import Switch from './Switch'

const switches = ['mentions', 'replies', 'keywords_enabled', 'random_enabled'] as const
const limits = {
  chance_percent: [0, 100],
  context_messages: [0, 20],
  channel_cooldown_seconds: [5, 3600],
  max_replies: [1, 30],
  period_seconds: [30, 3600],
  viewer_cooldown_seconds: [5, 3600],
}

export default function AutoReplies() {
  const text = useCatalog(aiText).autoReplies
  const setLabel = useCommandSetLabel()
  const { fmt } = useI18n()
  const [data, setData] = useState<AutoReplyResponse>()
  const [error, setError] = useState('')
  const saved = useRef<AutoReplySettings | undefined>(undefined)
  const queue = useRef(Promise.resolve())

  useEffect(() => {
    let active = true
    void (async () => {
      try {
        const result = await (await waitForBridge()).get_auto_replies()
        if (!result.ok) throw new Error(result.error ?? text.loadFailed)
        if (active) {
          saved.current = result.settings
          setData(result)
        }
      } catch (reason) {
        if (active) setError(reason instanceof Error ? reason.message : text.loadFailed)
      }
    })()
    return () => { active = false }
  }, [text.loadFailed])

  // A field can blur just before a switch changes. Merge each edit into the last successful save.
  const save = (patch: Partial<AutoReplySettings>) => {
    queue.current = queue.current.then(async () => {
      try {
        const result = await (await waitForBridge()).save_auto_replies({ ...saved.current!, ...patch })
        if (!result.ok) throw new Error(result.error ?? text.saveFailed)
        saved.current = result.settings
        setData(result)
        setError('')
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : text.saveFailed)
      }
    })
  }

  const settings = data?.settings
  const toggle = (key: typeof switches[number] | 'web_search') => settings && <div className="ai-field-label" key={key}>
    <Switch checked={settings[key]} onCheckedChange={(checked) => save({ [key]: checked })}>{text.labels[key]}</Switch>
    <HelpTip label={text.labels[key]}>{text.help[key]}</HelpTip>
  </div>
  const label = (key: keyof AutoReplySettings) => <span className="ai-field-label">
    <label htmlFor={"auto-reply-" + key}>{text.labels[key]}</label>
    <HelpTip label={text.labels[key]}>{text.help[key]}</HelpTip>
  </span>
  const number = (key: keyof typeof limits) => <div className="form-field">
    {label(key)}
    <input type="number" id={"auto-reply-" + key} min={limits[key][0]} max={limits[key][1]} required
      defaultValue={settings?.[key]} onKeyDown={(event) => {
        if (event.key === 'Enter') event.currentTarget.blur()
      }} onBlur={({ currentTarget: input }) => {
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
      const values = currentTarget.value.split(separator).map((line) => line.trim()).filter(Boolean)
      if (values.join(separator) !== settings?.[key].join(separator)) save({ [key]: values })
    }
    return <div className="form-field">
      {label(key)}
      {key === 'keywords'
        ? <textarea id={"auto-reply-" + key} rows={3} defaultValue={settings?.[key].join('\n')} onBlur={commit} />
        : <input id={"auto-reply-" + key} defaultValue={settings?.[key].join(', ')} onBlur={commit}
          onKeyDown={(event) => { if (event.key === 'Enter') event.currentTarget.blur() }} />}
    </div>
  }

  return <AIBehaviorSection id="ai-auto-replies" title={text.title} helpLabel={text.title} description={text.description}
    badges={data && <p className="muted">{setLabel.name({ key: data.command_set, name: data.name, saved: true })}</p>}
    footer={error && <p className="inline-error" role="alert">{error}</p>}>
    {settings && <>
      <p className="setting-effect">{text.cost}</p>
      <div className="auto-reply-fields">
        {switches.map(toggle)}
        {list('keywords')}
        {number('chance_percent')}
      </div>
      <Accordion id="auto-reply-advanced" title={text.advanced}>
        {toggle('web_search')}
        <div className="auto-reply-fields numbers">
          {number('max_replies')}
          {number('period_seconds')}
          {number('context_messages')}
          {number('channel_cooldown_seconds')}
          {number('viewer_cooldown_seconds')}
          {list('ignored_logins')}
        </div>
      </Accordion>
    </>}
  </AIBehaviorSection>
}
