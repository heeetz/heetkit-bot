import { type ReactNode, useEffect, useRef, useState } from 'react'
import AccordionHeader from './AccordionHeader'
import HelpTip from './HelpTip'

interface AccordionProps {
  id: string
  title: string
  description?: ReactNode
  helpLabel?: string
  badges?: ReactNode
  children: ReactNode
  className?: string
  /** Always-visible content under a static title; the toggle row below it then opens the content. */
  summary?: ReactNode
  toggleLabel?: string
}

/** A single-level, mounted accordion used for long settings editors. */
export default function Accordion({
  id,
  title,
  description,
  helpLabel = title,
  badges,
  children,
  className = '',
  summary,
  toggleLabel = title,
}: AccordionProps) {
  const [open, setOpen] = useState(false)
  const root = useRef<HTMLElement | null>(null)
  const contentId = `${id}-content`

  useEffect(() => {
    const element = root.current
    if (!element) return
    const openFromNavigation = () => setOpen(true)
    element.addEventListener('accordion:open', openFromNavigation)
    return () => element.removeEventListener('accordion:open', openFromNavigation)
  }, [])

  return (
    <article
      ref={root}
      className={`card accordion-card ${className}`.trim()}
      id={id}
      data-accordion-id={id}
      data-accordion-open={open ? 'true' : 'false'}
    >
      {summary === undefined
        ? <AccordionHeader title={<span role="heading" aria-level={2}>{title}</span>}
          helpLabel={helpLabel} help={description} expanded={open} contentId={contentId}
          onToggle={() => setOpen((current) => !current)} badges={badges} ariaLabel={title} />
        : <>
          <div className="accordion-header accordion-static-header">
            <h2 className="accordion-title">{title}</h2>
            {badges && <div className="accordion-badges">{badges}</div>}
            {description && <HelpTip label={helpLabel}>{description}</HelpTip>}
          </div>
          <div className="accordion-summary">{summary}</div>
          <AccordionHeader title={toggleLabel} expanded={open} contentId={contentId}
            onToggle={() => setOpen((current) => !current)} ariaLabel={toggleLabel} />
        </>}
      <div id={contentId} className="accordion-content" hidden={!open}>
        {children}
      </div>
    </article>
  )
}
