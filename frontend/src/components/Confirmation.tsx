import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'
import { common } from '../i18n/common'
import { useCatalog } from '../i18n/core'

export interface ConfirmationRequest {
  title: string
  description: string
  /** The confirm button names the action ("Remove key"), never a bare "Confirm". */
  confirmLabel: string
  danger?: boolean
}

interface ConfirmationProps extends ConfirmationRequest {
  onConfirm: () => void
  onCancel: () => void
}

/** Asks with the themed dialog and resolves to the answer; render the returned element once. */
export function useConfirmation(): [(request: ConfirmationRequest) => Promise<boolean>, ReactNode] {
  const [request, setRequest] = useState<ConfirmationRequest | null>(null)
  const result = useRef<((confirmed: boolean) => void) | null>(null)
  useEffect(() => () => { result.current?.(false) }, [])
  const finish = (confirmed: boolean) => {
    setRequest(null)
    result.current?.(confirmed)
    result.current = null
  }
  const ask = (next: ConfirmationRequest) => new Promise<boolean>((resolve) => {
    result.current?.(false)
    result.current = resolve
    setRequest(next)
  })
  return [ask, request && <Confirmation {...request} onConfirm={() => finish(true)} onCancel={() => finish(false)} />]
}

export default function Confirmation({ title, description, confirmLabel, danger = false, onConfirm, onCancel }: ConfirmationProps) {
  const text = useCatalog(common)
  const dialog = useRef<HTMLDialogElement>(null)
  const cancel = useRef<HTMLButtonElement>(null)
  const titleId = useId()
  const descriptionId = useId()

  useEffect(() => {
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const element = dialog.current!
    element.showModal()
    cancel.current?.focus()
    return () => {
      element.close()
      if (previousFocus?.isConnected) previousFocus.focus()
    }
  }, [])

  const handleKeyDown = (event: KeyboardEvent<HTMLDialogElement>) => {
    if (event.key === 'Escape') {
      event.preventDefault()
      onCancel()
    } else if (event.key === 'Tab') {
      const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button'))
      const next = event.shiftKey ? buttons[0] : buttons[buttons.length - 1]
      if (document.activeElement === next) {
        event.preventDefault()
        const target = event.shiftKey ? buttons[buttons.length - 1] : buttons[0]
        target?.focus()
      }
    }
  }

  return (
    <dialog ref={dialog} className="confirmation-dialog" aria-labelledby={titleId} aria-describedby={descriptionId}
      onKeyDown={handleKeyDown} onCancel={(event) => { event.preventDefault(); onCancel() }}>
      <h2 id={titleId}>{title}</h2>
      <p id={descriptionId}>{description}</p>
      <div className="confirmation-actions">
        <button ref={cancel} type="button" className="secondary" onClick={onCancel}>{text.cancel}</button>
        <button type="button" className={danger ? 'danger' : 'primary'} onClick={onConfirm}>{confirmLabel}</button>
      </div>
    </dialog>
  )
}
