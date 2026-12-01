import { useLayoutEffect } from 'react'
import { waitForBridge } from './bridge'
import type { ConfirmationRequest } from './components/Confirmation'
import { aboutText } from './i18n/about'
import { catalogFor, fmt } from './i18n/core'

// Desktop pages keep their editors mounted when the operator navigates away.
// Editor names are stable English ids; the prompt shows them in the UI language.
const unsavedEditors = new Set<string>()

export function useRestartDraft(editor: string, dirty: boolean) {
  useLayoutEffect(() => {
    if (!dirty) return
    unsavedEditors.add(editor)
    return () => { unsavedEditors.delete(editor) }
  }, [editor, dirty])
}

type Confirm = (request: ConfirmationRequest) => Promise<boolean>

/** Asks through `useConfirmation` when unsaved editors would be lost by the restart. */
export async function confirmDesktopRestart(confirm: Confirm, savedEditor?: string) {
  const pending = [...unsavedEditors].filter((editor) => editor !== savedEditor)
  if (!pending.length) return true
  const text = catalogFor(aboutText).restart
  const names: Record<string, string> = text.editors
  return confirm({ title: text.title, description: fmt(text.prompt, { editors: pending.map((editor) => names[editor] ?? editor).join(', ') }),
    confirmLabel: text.confirm, danger: true })
}

export async function restartDesktop(confirm: Confirm, savedEditor?: string) {
  if (!await confirmDesktopRestart(confirm, savedEditor)) return false
  const result = await (await waitForBridge()).restart_desktop()
  if (!result.ok) throw new Error(result.error ?? catalogFor(aboutText).restart.failed)
  return true
}
