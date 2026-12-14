import { useEffect, useRef, useState } from 'react'
import { waitForBridge } from './bridge'

const LOGIN = /^[a-z0-9_]{1,25}$/
const normalize = (login: string) => login.trim().toLowerCase().replace(/^[@#]/, '')

async function lookup(clientId: string, logins: string[]): Promise<Record<string, string>> {
  const result = await (await waitForBridge()).lookup_twitch_user_ids(clientId.trim(), logins)
  if (!result.ok) throw new Error(result.error ?? '')
  return result.user_ids ?? {}
}

/**
 * IDs for [login, id] pairs, looking up the blank ones in one request. A pair without a
 * usable login keeps its ID, so the save's own validation reports it.
 */
export async function resolveTwitchIds(clientId: string, pairs: [string, string][], notFound: (login: string) => string) {
  const missing = [...new Set(pairs.filter(([login, id]) => !id.trim() && LOGIN.test(normalize(login))).map(([login]) => normalize(login)))]
  if (!missing.length) return pairs.map(([, id]) => id.trim())
  const found = await lookup(clientId, missing)
  return pairs.map(([login, id]) => {
    if (id.trim() || !missing.includes(normalize(login))) return id.trim()
    if (!found[normalize(login)]) throw new Error(notFound(normalize(login)))
    return found[normalize(login)]
  })
}

export type TwitchIdLookup = { state: '' | 'searching' | 'not_found' | 'failed', login: string, error: string }

/** Fill a blank user ID from its login shortly after typing stops. */
export function useTwitchIdAutofill(clientId: string, login: string, userId: string, setUserId: (id: string) => void): TwitchIdLookup {
  const [lookupState, setLookupState] = useState<TwitchIdLookup>({ state: '', login: '', error: '' })
  const apply = useRef(setUserId)
  apply.current = setUserId
  useEffect(() => {
    const wanted = normalize(login)
    setLookupState({ state: '', login: wanted, error: '' })
    if (userId.trim() || !LOGIN.test(wanted) || !clientId.trim()) return
    let current = true
    const timer = window.setTimeout(() => {
      setLookupState({ state: 'searching', login: wanted, error: '' })
      lookup(clientId, [wanted]).then((found) => {
        if (!current) return
        if (found[wanted]) apply.current(found[wanted])
        setLookupState({ state: found[wanted] ? '' : 'not_found', login: wanted, error: '' })
      }, (reason: unknown) => {
        if (current) setLookupState({ state: 'failed', login: wanted, error: reason instanceof Error ? reason.message : '' })
      })
    }, 600)
    return () => { current = false; window.clearTimeout(timer) }
  }, [clientId, login, userId])
  return lookupState
}
