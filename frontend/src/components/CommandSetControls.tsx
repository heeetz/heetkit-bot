import { useEffect, useState } from 'react'
import { type CommandSet, type CommandSetsResponse, waitForBridge } from '../bridge'
import { commandsText } from '../i18n/commands'
import { useCatalog, useI18n } from '../i18n/core'
import { useConfirmation } from './Confirmation'
import HelpTip from './HelpTip'
import { Select } from './Select'

/** A channel's settings by name, marking the connected channel. */
export function useCommandSetLabel() {
  const { channelSet: text } = useCatalog(commandsText)
  const { fmt } = useI18n()
  const name = (set: CommandSet) => set.name || (set.key === 'unassigned' ? text.unassigned : fmt(text.unknown, { id: set.key }))
  return {
    name,
    label: (set: CommandSet, connected?: string) => set.key === connected ? fmt(text.connected, { name: name(set) }) : name(set),
  }
}

/** Commands page header: which channel's settings are loaded, and copying them to another channel. */
export default function CommandSetControls({ onChanged, onError, onNotice }: {
  /** Reloads the pages after the loaded settings changed. */
  onChanged: () => void
  onError: (message: string) => void
  onNotice: (message: string) => void
}) {
  const { channelSet: text } = useCatalog(commandsText)
  const { fmt } = useI18n()
  const [sets, setSets] = useState<CommandSetsResponse | null>(null)
  const [busy, setBusy] = useState(false)
  const [confirm, confirmation] = useConfirmation()

  useEffect(() => {
    void (async () => {
      try {
        const result = await (await waitForBridge()).get_command_sets()
        if (!result.ok) throw new Error(result.error ?? text.loadFailed)
        setSets(result)
      } catch (reason) {
        onError(reason instanceof Error ? reason.message : text.loadFailed)
      }
    })()
  }, [onError, text.loadFailed])

  const setLabel = useCommandSetLabel()
  const name = setLabel.name
  const label = (set: CommandSet) => setLabel.label(set, sets?.connected)
  const all = sets?.sets ?? []
  const active = all.find((set) => set.key === sets?.active)

  const run = async (action: () => Promise<CommandSetsResponse>, notice = '') => {
    setBusy(true)
    try {
      const result = await action()
      if (!result.ok) throw new Error(result.error ?? text.loadFailed)
      setSets(result)
      if (notice) onNotice(notice)
      onChanged()
    } catch (reason) {
      onError(reason instanceof Error ? reason.message : text.loadFailed)
    } finally {
      setBusy(false)
    }
  }

  const copy = async (key: string) => {
    const target = all.find((set) => set.key === key)
    if (!target || !active) return
    const names = { target: name(target), source: name(active) }
    if (!await confirm({ title: fmt(text.confirmCopy.title, names), description: fmt(text.confirmCopy.description, names),
      confirmLabel: text.confirmCopy.confirm, danger: true })) return
    await run(async () => (await waitForBridge()).copy_command_set(key, true, active.key), fmt(text.copied, names))
  }

  return <div className="command-set-controls">
    <Select aria-label={text.label} value={sets?.active ?? ''} disabled={!sets || busy}
      options={all.map((set) => ({ value: set.key, label: label(set) }))}
      onChange={(key) => void run(async () => (await waitForBridge()).select_command_set(key))} />
    {all.length > 1 && <Select aria-label={text.copyLabel} value="" placeholder={text.copyTo} disabled={!sets || busy}
      options={all.filter((set) => set.key !== sets?.active).map((set) => ({ value: set.key, label: label(set) }))}
      onChange={(key) => void copy(key)} />}
    <HelpTip label={text.helpLabel}><ul>{text.help.map((tip) => <li key={tip}>{tip}</li>)}</ul></HelpTip>
    {confirmation}
  </div>
}
