import { BookmarkSimple, Check, CheckCircle, Clock, MagnifyingGlass, UserCircle, WifiSlash } from '@phosphor-icons/react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useParams } from 'react-router-dom'

import { accessAssessment, AssessmentHttpError, getAssessmentMetadata, getAssessmentResult, getPracticeBundle, restoreAssessmentSession, saveAssessmentResponses, searchAssessmentRoster, startAssessmentAttempt, submitAssessmentAttempt, type AssessmentRosterMatch } from '../assessment/api'
import { enqueueAssessmentResponse, listAssessmentOutbox, removeAssessmentOutbox } from '../assessment/outbox'
import { pruneUnreachableResponses, reachableItems } from '../assessment/learnerRuntime'
import { scorePractice } from '../assessment/practiceScoring'
import { type AssessmentDocument, type AssessmentItem } from '../assessment/types'
import { AssessmentLearnerQuestion } from '../components/assessment/AssessmentLearnerQuestion'
import './assessment.css'

type ResponseMap = Record<string, Record<string, unknown>>
type Result = { status: string; released: boolean; score?: { points: string; maximumPoints: string }; needsGrading?: boolean }
const mutationKey = () => globalThis.crypto?.randomUUID?.() ?? `assessment-${Date.now()}-${Math.random()}`
const sessionKey = (publicId: string) => `pathlab-assessment-session:${publicId}`
const practiceKey = (publicId: string) => `pathlab-assessment-practice:${publicId}`
const submissionTimeoutMs = 12_000
const statusTimeoutMs = 5_000
const isSubmitted = (status: string) => status === 'submitted' || status === 'auto_submitted'
function storedSession(publicId: string) {
  try { return sessionStorage.getItem(sessionKey(publicId)) ?? '' } catch { return '' }
}
const responseFor = (item: AssessmentItem, responses: ResponseMap) => responses[item.id] ?? {}

function answered(item: AssessmentItem, responses: ResponseMap) {
  const value = responseFor(item, responses)
  if (item.type === 'information' || item.type === 'section-information') return true
  if (item.type === 'multiple-choice' || item.type === 'dropdown') return Boolean(value.optionId || value.other)
  if (item.type === 'checkboxes') return Array.isArray(value.optionIds) && value.optionIds.length > 0
  if (item.type === 'rating') return Number(value.value) >= 1
  if (item.type === 'diagnostic-field') return Boolean(value.selection || value.diagnosis)
  return Boolean(String(value.text ?? '').trim())
}

export function AssessmentStudentPage() {
  const { publicId = '' } = useParams()
  return <AssessmentStudentSession key={publicId} publicId={publicId} />
}

function AssessmentStudentSession({ publicId }: { publicId: string }) {
  const [document, setDocument] = useState<AssessmentDocument | null>(null)
  const [assets, setAssets] = useState<Record<string, string>>({})
  const [mode, setMode] = useState<'practice' | 'formative' | 'quiz'>('practice')
  const [status, setStatus] = useState('Opening assessment…')
  const [csrf, setCsrf] = useState(() => storedSession(publicId))
  const [storageWarning, setStorageWarning] = useState('')
  const [attemptId, setAttemptId] = useState('')
  const [responses, setResponses] = useState<ResponseMap>({})
  const [revisions, setRevisions] = useState<Record<string, number>>({})
  const [marked, setMarked] = useState<Set<string>>(new Set())
  const [current, setCurrent] = useState(0)
  const [reviewing, setReviewing] = useState(false)
  const [submissionState, setSubmissionState] = useState<'idle' | 'pending' | 'retry' | 'unconfirmed'>('idle')
  const submissionInFlight = useRef(false)
  const [result, setResult] = useState<Result | null>(null)
  const [identifier, setIdentifier] = useState('')
  const [selectedLearner, setSelectedLearner] = useState<AssessmentRosterMatch | null>(null)
  const [rosterMatches, setRosterMatches] = useState<AssessmentRosterMatch[]>([])
  const [rosterSearching, setRosterSearching] = useState(false)
  const [rosterSearchError, setRosterSearchError] = useState('')
  const [rosterSearchCompleted, setRosterSearchCompleted] = useState('')
  const [accessCode, setAccessCode] = useState('')
  const [administrationStatus, setAdministrationStatus] = useState('open')
  const [accessError, setAccessError] = useState(false)
  const [entering, setEntering] = useState(false)
  const [takeover, setTakeover] = useState(false)
  const [online, setOnline] = useState(navigator.onLine)
  const [mobilePanel, setMobilePanel] = useState<'slide' | 'answer'>('slide')
  const [duration, setDuration] = useState(0)
  const [startedAt, setStartedAt] = useState('')
  const [remaining, setRemaining] = useState(0)
  const [practiceExpiry, setPracticeExpiry] = useState(() => Date.now() + 30 * 24 * 60 * 60 * 1000)
  const syncTimer = useRef<number | null>(null)
  const responseGeneration = useRef(0)
  const pendingLocalWrites = useRef(0)
  const clockAnchor = useRef({ server: Date.now(), monotonic: performance.now() })

  const restore = useCallback(async (token: string) => {
    const session = await restoreAssessmentSession(token)
    const serverTime = Date.parse(session.serverTime ?? '')
    clockAnchor.current = { server: Number.isFinite(serverTime) ? serverTime : Date.now(), monotonic: performance.now() }
    setDocument(session.manifest)
    if (session.attempt) {
      if (session.attempt.status !== 'active') {
        setResult({ status: session.attempt.status, released: false })
        const restoredResult = await getAssessmentResult(session.attempt.id, token)
          .catch(() => ({ status: session.attempt!.status, released: false }))
        setResult(restoredResult)
        setStatus('Submitted')
        return
      }
      setAttemptId(session.attempt.id)
      setResponses(Object.fromEntries(session.attempt.responses.map((entry) => [entry.itemId, entry.response])))
      setRevisions(Object.fromEntries(session.attempt.responses.map((entry) => [entry.itemId, entry.revision])))
      setStartedAt(session.attempt.startedAt)
    }
    setStatus('Saved')
  }, [])

  useEffect(() => {
    let cancelled = false
    const storedToken = storedSession(publicId)
    void getAssessmentMetadata(publicId).then(async (metadata) => {
      if (cancelled) return
      setMode(metadata.mode)
      setAdministrationStatus(metadata.status)
      setDuration(metadata.durationSeconds)
      setPracticeExpiry(Math.min(
        Date.now() + 30 * 24 * 60 * 60 * 1000,
        metadata.closesAt ? new Date(metadata.closesAt).getTime() + 24 * 60 * 60 * 1000 : Number.POSITIVE_INFINITY,
      ))
      setAssets(metadata.assets ?? {})
      if (metadata.mode === 'practice') {
        const bundle = await getPracticeBundle(publicId)
        if (cancelled) return
        setDocument(bundle.definition)
        setAssets(bundle.assets ?? {})
        try {
          const cached = localStorage.getItem(practiceKey(publicId))
          if (cached) {
            try {
              const parsed = JSON.parse(cached) as { expiresAt: number; responses: ResponseMap }
              if (parsed.expiresAt > Date.now() && parsed.responses && typeof parsed.responses === 'object') setResponses(parsed.responses)
            } catch { /* Ignore malformed local practice data. */ }
          }
          setStatus('Stored only in this browser')
        } catch {
          setStorageWarning('Practice answers are kept only in memory for this tab and will be lost on reload.')
          setStatus('Memory only — lost on reload')
        }
      } else if (storedToken) {
        await restore(storedToken).catch((error: unknown) => {
          if (cancelled) return
          if (error instanceof AssessmentHttpError && (error.status === 401 || error.status === 403)) {
            try { sessionStorage.removeItem(sessionKey(publicId)) } catch { /* The rejected session remains unusable. */ }
            setCsrf('')
            setDocument(metadata.manifest)
          } else {
            setStatus('Connection interrupted. Reconnect and reload to resume.')
          }
        })
      } else {
        setDocument(metadata.manifest)
        setStatus('Sign in to begin')
      }
    }).catch(() => setStatus('Assessment unavailable'))
    return () => { cancelled = true }
  }, [publicId, restore])

  useEffect(() => {
    if (!startedAt || mode === 'practice') return
    const updateClock = () => {
      const now = clockAnchor.current.server + performance.now() - clockAnchor.current.monotonic
      setRemaining(Math.max(0, Math.min(duration, duration - Math.floor((now - new Date(startedAt).getTime()) / 1000))))
    }
    updateClock()
    const timer = window.setInterval(updateClock, 1000)
    return () => window.clearInterval(timer)
  }, [duration, mode, startedAt])

  const syncOutbox = useCallback(async (signal?: AbortSignal) => {
    if (!attemptId || !csrf || !navigator.onLine) return
    const generation = responseGeneration.current
    const pending = await listAssessmentOutbox(attemptId)
    signal?.throwIfAborted()
    const latestPending = new Map<string, typeof pending[number]>()
    pending.forEach((entry) => {
      const current = latestPending.get(entry.itemId)
      if (!current || entry.revision > current.revision) latestPending.set(entry.itemId, entry)
    })
    if (latestPending.size) {
      setResponses((currentResponses) => ({ ...currentResponses, ...Object.fromEntries([...latestPending].map(([itemId, entry]) => [itemId, entry.response])) }))
      setRevisions((currentRevisions) => ({ ...currentRevisions, ...Object.fromEntries([...latestPending].map(([itemId, entry]) => [itemId, entry.revision])) }))
    }
    for (let index = 0; index < pending.length; index += 10) {
      const batch = pending.slice(index, index + 10)
      try {
        await saveAssessmentResponses(attemptId, csrf, mutationKey(), batch.map(({ itemId, revision, response }) => ({ itemId, revision, response })), signal)
        await removeAssessmentOutbox(batch.map((entry) => entry.id))
      } catch (error) {
        if (!(error instanceof AssessmentHttpError) || error.detail.code !== 'ASSESSMENT_RESPONSE_CONFLICT') throw error
        const authoritative = error.detail.authoritative as Array<{ itemId: string; revision: number; response: Record<string, unknown> }>
        setResponses((currentResponses) => ({ ...currentResponses, ...Object.fromEntries(authoritative.map((entry) => [entry.itemId, entry.response])) }))
        setRevisions((currentRevisions) => ({ ...currentRevisions, ...Object.fromEntries(authoritative.map((entry) => [entry.itemId, entry.revision])) }))
        await removeAssessmentOutbox(batch.filter((entry) => authoritative.some((server) => server.itemId === entry.itemId)).map((entry) => entry.id))
        setStatus('Conflict — server response restored')
        return
      }
    }
    const remaining = await listAssessmentOutbox(attemptId)
    signal?.throwIfAborted()
    const synced = navigator.onLine && generation === responseGeneration.current && pendingLocalWrites.current === 0 && remaining.length === 0
    if (synced) setStatus('Saved')
    return synced
  }, [attemptId, csrf])

  useEffect(() => {
    const connected = () => { setOnline(true); void syncOutbox().catch(() => setStatus('Saved locally — retrying')) }
    const disconnected = () => setOnline(false)
    window.addEventListener('online', connected)
    window.addEventListener('offline', disconnected)
    return () => { window.removeEventListener('online', connected); window.removeEventListener('offline', disconnected) }
  }, [syncOutbox])

  useEffect(() => {
    void syncOutbox().catch(() => setStatus('Saved locally — retrying'))
  }, [syncOutbox])

  useEffect(() => () => {
    if (syncTimer.current !== null) window.clearTimeout(syncTimer.current)
  }, [])

  useEffect(() => {
    if (selectedLearner || identifier.trim().length < 2 || !accessCode.trim() || mode === 'practice') {
      setRosterMatches([])
      setRosterSearching(false)
      setRosterSearchCompleted('')
      return
    }
    let cancelled = false
    const timer = window.setTimeout(() => {
      setRosterSearching(true)
      setRosterSearchError('')
      void searchAssessmentRoster(publicId, identifier.trim(), accessCode.trim()).then((result) => {
        if (!cancelled) setRosterMatches(result.items)
      }).catch(() => {
        if (!cancelled) {
          setRosterMatches([])
          setRosterSearchError('Check the access code, then search again.')
        }
      }).finally(() => {
        if (!cancelled) {
          setRosterSearching(false)
          setRosterSearchCompleted(identifier.trim())
        }
      })
    }, 250)
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [accessCode, identifier, mode, publicId, selectedLearner])

  async function enter(kind: 'anonymous' | 'roster') {
    if (entering || (kind === 'roster' && !selectedLearner)) return
    setEntering(true)
    try {
      const access = await accessAssessment({ kind, publicId, studentIdentifier: selectedLearner?.identifier, accessCode, takeover })
      try { sessionStorage.setItem(sessionKey(publicId), access.csrfToken) }
      catch { setStorageWarning('Session access is held only in this tab. Reloading may require re-entry; server-confirmed answers remain saved.') }
      setAccessError(false)
      await startAssessmentAttempt(access.csrfToken, mutationKey())
      await restore(access.csrfToken)
      // Reveal answer controls only after the attempt and its restored state exist.
      setCsrf(access.csrfToken)
    } catch { setAccessError(true) }
    finally { setEntering(false) }
  }

  function update(item: AssessmentItem, response: Record<string, unknown>) {
    setResponses((currentResponses) => {
      const unpruned = { ...currentResponses, [item.id]: response }
      const next = document ? pruneUnreachableResponses(document, unpruned) : unpruned
      if (mode === 'practice') {
        try { localStorage.setItem(practiceKey(publicId), JSON.stringify({ responses: next, expiresAt: practiceExpiry })) }
        catch {
          setStorageWarning('Practice answers are kept only in memory for this tab and will be lost on reload.')
          setStatus('Memory only — lost on reload')
        }
      }
      return next
    })
    if (mode !== 'practice' && attemptId) {
      responseGeneration.current += 1
      pendingLocalWrites.current += 1
      const revision = (revisions[item.id] ?? 0) + 1
      setRevisions((currentRevisions) => ({ ...currentRevisions, [item.id]: revision }))
      setStatus(navigator.onLine ? 'Saving…' : 'Offline — queued')
      void enqueueAssessmentResponse({ id: `${attemptId}:${item.id}:${revision}`, publicId, attemptId, itemId: item.id, revision, response, createdAt: Date.now() }).then(() => {
        pendingLocalWrites.current -= 1
        if (syncTimer.current !== null) window.clearTimeout(syncTimer.current)
        syncTimer.current = window.setTimeout(() => { void syncOutbox().catch(() => setStatus('Saved locally — retrying')) }, 750)
      }, () => { pendingLocalWrites.current -= 1; setStatus('Could not save on this device. Keep this page open and retry.') })
    }
  }

  async function submit() {
    if (!document) return
    const items = reachableItems(document, responses)
    const missing = items.find((item) => item.required && !answered(item, responses))
    if (missing) { setCurrent(items.indexOf(missing)); setReviewing(false); return }
    if (mode === 'practice') {
      const score = scorePractice(document, responses)
      setResult({ status: 'submitted', released: true, score: { points: String(score.points), maximumPoints: String(score.maximumPoints) }, needsGrading: Object.values(score.breakdown).some((value) => value === null) })
      return
    }
    if (!attemptId || !csrf || submissionInFlight.current) return
    submissionInFlight.current = true
    setSubmissionState('pending')
    try {
      let submitted: Pick<Result, 'status' | 'needsGrading'>
      try {
        const signal = AbortSignal.timeout(submissionTimeoutMs)
        if (!(await syncOutbox(signal))) throw new Error('Answers are still syncing')
        // The server accepts one final submission per attempt and stores its receipt.
        // Derive the key from the server's attempt ID so retries also survive reload.
        submitted = await submitAssessmentAttempt(attemptId, csrf, `final-submit:${attemptId}`, signal)
      } catch {
        // A timeout can occur after commit. Give the status read its own deadline.
        const session = await restoreAssessmentSession(csrf, AbortSignal.timeout(statusTimeoutMs))
        const attempt = session.attempt
        if (session.publicId !== publicId || attempt?.id !== attemptId) {
          setSubmissionState('unconfirmed')
          return
        }
        if (!isSubmitted(attempt.status)) {
          setSubmissionState(attempt.status === 'active' ? 'retry' : 'unconfirmed')
          return
        }
        submitted = { status: attempt.status }
      }
      if (!isSubmitted(submitted.status)) {
        setSubmissionState('unconfirmed')
        return
      }
      const acknowledged = { ...submitted, released: false }
      setResult(acknowledged)
      const released = await getAssessmentResult(attemptId, csrf, AbortSignal.timeout(statusTimeoutMs)).catch(() => acknowledged)
      setResult({ ...released, needsGrading: submitted.needsGrading })
    } catch {
      setSubmissionState('unconfirmed')
    } finally {
      submissionInFlight.current = false
    }
  }

  const items = useMemo(() => document ? reachableItems(document, responses) : [], [document, responses])
  const allAnswered = useMemo(() => items.every((item) => !item.required || answered(item, responses)), [items, responses])
  useEffect(() => {
    if (!attemptId) return
    const reachable = new Set(items.map((item) => item.id))
    void listAssessmentOutbox(attemptId).then((entries) => removeAssessmentOutbox(entries.filter((entry) => !reachable.has(entry.itemId)).map((entry) => entry.id)))
  }, [attemptId, items])
  useEffect(() => setCurrent((index) => Math.min(index, Math.max(items.length - 1, 0))), [items.length])
  if (!document) return <main className="assessment-loading"><p role="status">{status}</p></main>
  if (mode !== 'practice' && !csrf && administrationStatus !== 'open') return <main className="assessment-entry"><h1>{document.title}</h1><p role="status">This assignment is not accepting responses. Your teacher must open responses before you can begin.</p><button type="button" onClick={() => window.location.reload()}>Check again</button></main>
  if (mode !== 'practice' && !csrf) return <main className="assessment-entry">
    <p className="assessment-kicker">{mode === 'quiz' ? 'Roster access' : 'Assessment access'}</p><h1>{document.title}</h1><p className="assessment-entry-intro">Choose your roster record before beginning. Typed text is never accepted as an identity.</p>
    {mode === 'formative' ? <button type="button" disabled={entering} onClick={() => void enter('anonymous')}>Continue anonymously</button> : null}
    <label>Access code<input autoComplete="one-time-code" value={accessCode} onChange={(event) => { setAccessCode(event.target.value); setSelectedLearner(null); setRosterSearchCompleted('') }} /></label>
    <div className="assessment-roster-identity"><label htmlFor="assessment-roster-search">Find your roster record</label><div className="assessment-roster-search"><MagnifyingGlass aria-hidden="true" /><input id="assessment-roster-search" role="combobox" aria-autocomplete="list" aria-expanded={rosterMatches.length > 0} aria-controls="assessment-roster-matches" autoComplete="off" placeholder="Search name, student ID, group, or subgroup" value={identifier} onChange={(event) => { setIdentifier(event.target.value); setSelectedLearner(null); setAccessError(false); setRosterSearchCompleted('') }} />{rosterSearching ? <span>Searching…</span> : null}</div>{rosterMatches.length ? <ul id="assessment-roster-matches" role="listbox" aria-label="Matching roster records">{rosterMatches.map((learner) => <li role="option" aria-selected={selectedLearner?.identifier === learner.identifier} key={learner.identifier}><button type="button" onClick={() => { setSelectedLearner(learner); setIdentifier(learner.displayName ?? learner.studentId); setRosterMatches([]); setRosterSearchError(''); setRosterSearchCompleted('') }}><UserCircle aria-hidden="true" /><span><strong>{learner.displayName ?? 'Unnamed learner'}</strong><small>{[learner.studentId, learner.group, learner.subgroup].filter(Boolean).join(' · ')}</small></span></button></li>)}</ul> : null}{selectedLearner ? <div className="assessment-roster-selected"><Check aria-hidden="true" /><span><strong>{selectedLearner.displayName}</strong><small>{[selectedLearner.studentId, selectedLearner.group, selectedLearner.subgroup].filter(Boolean).join(' · ')}</small></span><button type="button" onClick={() => { setSelectedLearner(null); setIdentifier(''); setRosterSearchCompleted('') }}>Change</button></div> : null}{rosterSearchError ? <p role="alert">{rosterSearchError}</p> : rosterSearchCompleted === identifier.trim() && !rosterMatches.length && !selectedLearner ? <p>No roster record matches that search.</p> : null}</div>
    {accessError ? <div role="alert"><p>Unable to access this assessment.</p><label><input type="checkbox" checked={takeover} onChange={(event) => setTakeover(event.target.checked)} /> Take over my active session on this device</label></div> : null}
    <button className="assessment-primary" type="button" disabled={entering || !selectedLearner} aria-busy={entering} onClick={() => void enter('roster')}>Begin assessment</button>
    {entering ? <p role="status">Starting assessment…</p> : null}
  </main>
  if (result) return <main className="assessment-result"><CheckCircle aria-hidden="true" /><h1>Assessment submitted</h1>{result.score ? <p className="assessment-result-score">{result.score.points} / {result.score.maximumPoints}</p> : <p>Results will appear after your teacher releases them.</p>}{result.needsGrading ? <p>Some answers are awaiting manual grading.</p> : null}</main>
  if (reviewing) {
    const pending = submissionState === 'pending'
    const retry = submissionState === 'retry' || submissionState === 'unconfirmed'
    return <main className="assessment-final-review">
      {storageWarning ? <p role="alert">{storageWarning}</p> : null}
      <h1>Review before submitting</h1>
      <ol>{items.filter((item) => item.type !== 'information' && item.type !== 'section-information').map((item, index) => <li key={item.id}>
        <button type="button" disabled={pending} onClick={() => { setCurrent(items.indexOf(item)); setReviewing(false) }}>
          Question {index + 1}: {answered(item, responses) ? 'Answered' : 'Not answered'}{marked.has(item.id) ? ' · Marked' : ''}
        </button>
      </li>)}</ol>
      {pending ? <p role="status">Submitting assessment…</p> : null}
      {submissionState === 'retry' ? <p role="alert">The server still shows this attempt as open. Check your connection and retry.</p> : null}
      {submissionState === 'unconfirmed' ? <p role="alert">We could not confirm your submission. Check your connection and retry, or reload to check its status.</p> : null}
      <button type="button" disabled={pending} onClick={() => setReviewing(false)}>Back</button>
      <button className="assessment-primary" type="button" disabled={pending || !allAnswered} onClick={() => void submit()}>
        {retry ? 'Retry submission' : 'Submit assessment'}
      </button>
    </main>
  }

  const item = items[current]
  const value = responseFor(item, responses)
  return <div className="assessment-student">
    <header className="assessment-student-header"><div className="assessment-brand"><span aria-hidden="true">▦</span><strong>PathLab</strong><small>Assessment</small></div><div aria-live="polite">{online ? <Clock aria-hidden="true" /> : <WifiSlash aria-hidden="true" />} <span>{mode === 'practice' ? status : `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, '0')} · ${status}`}</span></div></header>
    <aside className="assessment-student-nav" aria-label="Question navigator"><p>Questions</p>{items.map((question, index) => <button key={question.id} type="button" aria-current={index === current ? 'step' : undefined} onClick={() => setCurrent(index)}>{index + 1}</button>)}</aside>
    <main className="assessment-student-main">{storageWarning ? <p role="alert">{storageWarning}</p> : null}<p className="assessment-kicker">Question {current + 1} of {items.length}</p><h1>{document.title}</h1>
      {item.type === 'diagnostic-field' ? <div className="assessment-mobile-tabs"><button type="button" aria-pressed={mobilePanel === 'slide'} onClick={() => setMobilePanel('slide')}>Slide</button><button type="button" aria-pressed={mobilePanel === 'answer'} onClick={() => setMobilePanel('answer')}>Answer</button></div> : null}
      <AssessmentLearnerQuestion item={item} value={value} assets={assets} mobilePanel={mobilePanel} onChange={(response) => update(item, response)} />
      <footer className="assessment-student-actions"><button type="button" aria-pressed={marked.has(item.id)} onClick={() => setMarked((currentMarked) => { const next = new Set(currentMarked); if (next.has(item.id)) next.delete(item.id); else next.add(item.id); return next })}><BookmarkSimple aria-hidden="true" />{marked.has(item.id) ? 'Marked for review' : 'Mark for review'}</button>{current > 0 ? <button type="button" onClick={() => setCurrent((index) => index - 1)}>Previous</button> : null}{current < items.length - 1 ? <button className="assessment-primary" type="button" onClick={() => setCurrent((index) => index + 1)}>Save & next</button> : <button className="assessment-primary" type="button" disabled={Boolean(item.required) && !answered(item, responses)} onClick={() => setReviewing(true)}><CheckCircle aria-hidden="true" /> Submit assessment</button>}</footer>
    </main>
  </div>
}
