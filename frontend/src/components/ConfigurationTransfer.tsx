import { useRef, useState, type ChangeEvent } from 'react'
import { useCatalog, useI18n } from '../i18n/core'
import { settingsText } from '../i18n/settings'
import { aiText } from '../i18n/ai'

import {
  type CommandSetsResponse,
  type ConfigurationImportPreviewResponse,
  type ConfigurationImportSection,
  TRANSFER_SECTIONS,
  type TransferSection,
  waitForBridge,
} from '../bridge'
import { useCommandSetLabel } from './CommandSetControls'
import EditorDialog from './EditorDialog'
import { Select } from './Select'
import Switch from './Switch'

const CHANNEL_SECTIONS: readonly TransferSection[] = TRANSFER_SECTIONS.slice(0, 6)
const SHARED_SECTIONS: readonly TransferSection[] = TRANSFER_SECTIONS.slice(6)

const MAX_ARCHIVE_BYTES = 1024 * 1024
const FALLBACK_EXPORT_FILENAME = 'heetkit-configuration.zip'

function bytesToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer)
  let binary = ''
  for (let offset = 0; offset < bytes.length; offset += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000))
  }
  return window.btoa(binary)
}

function base64ToBlob(value: string): Blob {
  const binary = window.atob(value)
  const bytes = new Uint8Array(binary.length)
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index)
  return new Blob([bytes], { type: 'application/zip' })
}

function safeExportFilename(filename: string): string {
  return /^[A-Za-z0-9][A-Za-z0-9._ -]{0,126}\.zip$/i.test(filename)
    && filename !== '.' && filename !== '..'
    ? filename
    : FALLBACK_EXPORT_FILENAME
}

interface SelectedImport {
  filename: string
  archiveBase64: string
  sections: TransferSection[]
  preview: ConfigurationImportPreviewResponse & {
    preview_token: string
    application_version: string
    format_version: number
    sections: NonNullable<ConfigurationImportPreviewResponse['sections']>
    effects: string[]
    preserved: string[]
  }
}

export default function ConfigurationTransfer() {
  const input = useRef<HTMLInputElement>(null)
  const [selection, setSelection] = useState<SelectedImport | null>(null)
  useRestartDraft('Configuration import', Boolean(selection))
  // The export window: which channel and sections; null while closed.
  const [exporting, setExporting] = useState<{ channel: string; sections: TransferSection[] } | null>(null)
  const [sets, setSets] = useState<CommandSetsResponse | null>(null)
  const setLabel = useCommandSetLabel()
  const [busy, setBusy] = useState<'export' | 'preview' | 'import' | ''>('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const text = useCatalog(settingsText).transfer
  const ai = useCatalog(aiText)
  const { fmt } = useI18n()
  const label = (labels: Record<string, string>, key: string) => Object.hasOwn(labels, key) ? labels[key] : key
  const detailText = (item: NonNullable<ConfigurationImportSection['details']>[number]) => {
    if (typeof item === 'string') return item
    const params = { ...item.params }
    if (typeof params.thinking === 'string') params.thinking = params.thinking === 'default' ? ai.setup.providerDefault : label(ai.setup.thinkingLevels, params.thinking)
    if (typeof params.search === 'string') params.search = label(text.details, params.search)
    if (typeof params.role === 'string') params.role = label(text.details, params.role)
    if (typeof params.mode === 'string') params.mode = label({ auto: ai.language.auto, limited: ai.language.limited }, params.mode)
    if (item.code === 'count' && typeof params.name === 'string') params.name = label(text.details, params.name)
    return Object.hasOwn(text.details, item.code) ? fmt((text.details as Record<string, string>)[item.code], params) : item.code
  }

  const resetSelection = () => {
    setSelection(null)
    if (input.current) input.current.value = ''
  }

  const loadSets = async () => {
    const result = await (await waitForBridge()).get_command_sets()
    if (!result.ok) throw new Error(result.error ?? text.previewFailed)
    setSets(result)
    return result
  }

  const openExport = async () => {
    setError('')
    setNotice('')
    try {
      const result = await loadSets()
      setExporting({ channel: result.active ?? '', sections: [...TRANSFER_SECTIONS] })
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : text.createFailed)
    }
  }

  const exportConfiguration = async () => {
    if (!exporting) return
    setBusy('export')
    setError('')
    setNotice('')
    try {
      const api = await waitForBridge()
      const all = exporting.sections.length === TRANSFER_SECTIONS.length
      const result = await api.export_configuration(exporting.channel || null, all ? null : exporting.sections)
      if (!result.ok) {
        throw new Error(result.error ?? text.createFailed)
      }
      setExporting(null)
      if (result.saved) {
        setNotice(text.saved)
        return
      }
      if (result.cancelled) {
        setNotice(text.exportCancelled)
        return
      }
      if (!result.archive_base64) throw new Error(text.createFailed)
      const blob = base64ToBlob(result.archive_base64)
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = safeExportFilename(result.filename ?? '')
      document.body.appendChild(anchor)
      try {
        anchor.click()
      } finally {
        anchor.remove()
        URL.revokeObjectURL(url)
      }
      setNotice(text.exported)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : text.createFailed)
    } finally {
      setBusy('')
    }
  }

  const previewImport = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]
    if (!file) return
    setSelection(null)
    setError('')
    setNotice('')
    if (!file.name.toLowerCase().endsWith('.zip')) {
      setError(text.chooseZip)
      event.target.value = ''
      return
    }
    if (file.size > MAX_ARCHIVE_BYTES) {
      setError(text.tooLarge)
      event.target.value = ''
      return
    }
    setBusy('preview')
    try {
      const archiveBase64 = bytesToBase64(await file.arrayBuffer())
      const api = await waitForBridge()
      const result = await api.preview_configuration_import(archiveBase64)
      if (!result.ok || !result.preview_token || !result.application_version
        || !Number.isInteger(result.format_version) || !Array.isArray(result.sections)) {
        throw new Error(result.error ?? text.previewFailed)
      }
      await loadSets().catch(() => setSets(null))
      setSelection({
        filename: file.name,
        archiveBase64,
        sections: result.sections.map((section) => section.name)
          .filter((name): name is TransferSection => (TRANSFER_SECTIONS as readonly string[]).includes(name)),
        preview: {
          ...result,
          preview_token: result.preview_token,
          application_version: result.application_version,
          format_version: result.format_version!,
          sections: result.sections,
          effects: Array.isArray(result.effects) ? result.effects : [],
          preserved: Array.isArray(result.preserved) ? result.preserved : [],
        },
      })
    } catch (reason) {
      resetSelection()
      setError(reason instanceof Error ? reason.message : text.previewFailed)
    } finally {
      setBusy('')
    }
  }

  const cancelImport = () => {
    resetSelection()
    setError('')
    setNotice(text.importCancelled)
  }

  const applyImport = async () => {
    if (!selection) return
    setBusy('import')
    setError('')
    setNotice('')
    try {
      const api = await waitForBridge()
      const result = await api.apply_configuration_import(
        selection.archiveBase64,
        selection.preview.preview_token,
        true,
        selection.sections,
      )
      if (!result.ok) throw new Error(result.error ?? text.importFailed)
      window.location.reload()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : text.importFailed)
      setBusy('')
    }
  }

  const toggle = (sections: TransferSection[], name: TransferSection, on: boolean) =>
    on ? TRANSFER_SECTIONS.filter((item) => item === name || sections.includes(item)) : sections.filter((item) => item !== name)
  const channelName = (key: string | undefined) => {
    const set = sets?.sets?.find((item) => item.key === key)
    return set ? setLabel.name(set) : key ?? ''
  }
  const sectionSwitches = (names: readonly TransferSection[], selected: TransferSection[], onChange: (next: TransferSection[]) => void) =>
    <div className="configuration-transfer-switches">{names.map((name) => <Switch key={name} checked={selected.includes(name)} disabled={Boolean(busy)}
      onCheckedChange={(on) => onChange(toggle(selected, name, on))}>{label(text.sectionNames, name)}</Switch>)}</div>

  return (
    <section className="card settings-page" id="configuration-transfer" aria-labelledby="configuration-transfer-heading" aria-busy={Boolean(busy)}>
      <div className="section-heading">
        <div>
          <h2 id="configuration-transfer-heading">{text.title}</h2>
          <p className="section-copy">{text.intro}</p>
        </div>
      </div>
      <div className="configuration-transfer-warning">
        <strong>{text.reviewTitle}</strong>
        <p>{text.reviewText}</p>
      </div>
      {error && !exporting && !selection && <p className="inline-error" role="alert">{error}</p>}
      {notice && <p className="configuration-transfer-notice" role="status">{notice}</p>}
      <div className="configuration-transfer-actions">
        <button className="secondary" disabled={Boolean(busy)} onClick={() => void openExport()}>{text.export}</button>
        <label className={`secondary file-button${busy ? ' disabled' : ''}`}>
          {busy === 'preview' ? text.checking : text.choose}
          <input ref={input} type="file" accept=".zip,application/zip" disabled={Boolean(busy)} onChange={(event) => void previewImport(event)} />
        </label>
        <span className="settings-hint">{text.limitHint}</span>
      </div>
      {exporting && (
        <EditorDialog id="configuration-export" title={text.exportTitle} closeLabel={text.close} busy={Boolean(busy)}
          error={error} onClose={() => setExporting(null)} className="configuration-transfer-dialog">
          <div className="command-dialog-panels configuration-transfer-body">
            <Switch checked={exporting.sections.length === TRANSFER_SECTIONS.length} disabled={Boolean(busy)}
              onCheckedChange={(on) => setExporting({ ...exporting, sections: on ? [...TRANSFER_SECTIONS] : [] })}>
              {text.everything}
            </Switch>
            <section aria-labelledby="configuration-export-channel">
              <h3 id="configuration-export-channel">{text.channelSections}</h3>
              <div className="form-field">
                <span className="settings-hint">{text.channel}</span>
                <Select aria-label={text.channel} value={exporting.channel} disabled={Boolean(busy)}
                  options={(sets?.sets ?? []).map((set) => ({ value: set.key, label: setLabel.label(set, sets?.connected) }))}
                  onChange={(channel) => setExporting({ ...exporting, channel })} />
              </div>
              {sectionSwitches(CHANNEL_SECTIONS, exporting.sections, (sections) => setExporting({ ...exporting, sections }))}
            </section>
            <section aria-labelledby="configuration-export-shared">
              <h3 id="configuration-export-shared">{text.sharedSections}</h3>
              {sectionSwitches(SHARED_SECTIONS, exporting.sections, (sections) => setExporting({ ...exporting, sections }))}
            </section>
          </div>
          <div className="command-dialog-footer">
            <button className="secondary" type="button" disabled={Boolean(busy)} onClick={() => setExporting(null)}>{text.cancel}</button>
            <button className="primary" type="button" disabled={Boolean(busy) || exporting.sections.length === 0}
              onClick={() => void exportConfiguration()}>{busy === 'export' ? text.exporting : text.exportAction}</button>
          </div>
        </EditorDialog>
      )}
      {selection && (
        <EditorDialog id="configuration-import" title={text.importTitle} closeLabel={text.close} busy={Boolean(busy)}
          error={error} onClose={cancelImport} className="configuration-transfer-dialog configuration-import-dialog">
          <div className="command-dialog-panels configuration-transfer-body configuration-import-body">
            <div>
              <h3>{text.previewTitle}</h3>
              <p className="settings-hint"><strong>{selection.filename}</strong>{fmt(text.previewMeta, { version: selection.preview.application_version, format: String(selection.preview.format_version) })}</p>
              {selection.preview.sections.some((section) => section.channel) && selection.preview.channel &&
                <p className="settings-hint">{fmt(text.importInto, { name: channelName(selection.preview.channel) })}</p>}
            </div>
            <div className="table-scroll">
              <table>
                <thead><tr><th>{text.included}</th><th>{text.incoming}</th><th>{text.current}</th></tr></thead>
                <tbody>{selection.preview.sections.map((section) => (
                  <tr key={section.name}><td>
                    <Switch checked={selection.sections.includes(section.name as TransferSection)} disabled={Boolean(busy)}
                      onCheckedChange={(on) => setSelection({ ...selection, sections: toggle(selection.sections, section.name as TransferSection, on) })}>
                      <strong>{label(text.sectionNames, section.name)}</strong>
                    </Switch>
                    {section.details && section.details.length > 0
                      ? <span className="configuration-import-details">{section.details.map(detailText).join(' · ')}</span> : null}
                  </td><td>{section.incoming_count}</td><td>{section.current_count}</td></tr>
                ))}</tbody>
              </table>
            </div>
            {selection.preview.effects.length > 0 && <div><strong>{text.effects}</strong><ul>{selection.preview.effects.map((effect) => <li key={effect}>{label(text.effectItems, effect)}</li>)}</ul></div>}
            {selection.preview.preserved.length > 0 && <div><strong>{text.preserved}</strong><ul>{selection.preview.preserved.map((item) => <li key={item}>{label(text.preservedItems, item)}</li>)}</ul></div>}
            <p className="configuration-import-confirmation">{text.confirmation}</p>
          </div>
          <div className="command-dialog-footer">
            <button className="secondary" type="button" disabled={Boolean(busy)} onClick={cancelImport}>{text.cancelImport}</button>
            <button className="danger" type="button" disabled={Boolean(busy) || selection.sections.length === 0}
              onClick={() => void applyImport()}>{busy === 'import' ? text.importing : text.confirm}</button>
          </div>
        </EditorDialog>
      )}
    </section>
  )
}
import { useRestartDraft } from '../desktopRestart'
