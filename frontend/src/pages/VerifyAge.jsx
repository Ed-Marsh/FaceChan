import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { ShieldCheck } from 'lucide-react'
import api from '../api/client'
import { useAuth } from '../context/AuthContext'
import { useSiteSettings } from '../context/SiteSettingsContext'

const POLL_MS = 4000
const POLL_LIMIT_MS = 120000

/**
 * The whole age-check flow, and where Didit sends the user back to. The result
 * always comes from our own server: anything Didit puts in the URL is ignored.
 * No age is named here — the limit lives in the operator's Didit workflow.
 */
export default function VerifyAge() {
  const { user } = useAuth()
  const { moderation_contact } = useSiteSettings()
  const [state, setState] = useState(null) // { required, status }
  const [error, setError] = useState('')
  const [starting, setStarting] = useState(false)
  const [timedOut, setTimedOut] = useState(false)
  const [inReview, setInReview] = useState(false)
  const [pollRun, setPollRun] = useState(0)

  const refresh = useCallback(async () => {
    try {
      const { data } = await api.get('/age-verification/status/')
      setState(data)
      setError('')
      if (!data.required) window.dispatchEvent(new Event('age-verification-changed'))
    } catch {
      setError('Could not check your verification status.')
    }
  }, [])

  useEffect(() => {
    if (user) refresh()
  }, [user?.username, refresh])

  // Coming Back from Didit can restore this page as it was left, mid-redirect.
  useEffect(() => {
    const restored = (event) => { if (event.persisted) setStarting(false) }
    window.addEventListener('pageshow', restored)
    return () => window.removeEventListener('pageshow', restored)
  }, [])

  useEffect(() => {
    if (state?.status !== 'pending') return undefined
    setTimedOut(false)
    const startedAt = Date.now()
    const timer = setInterval(() => {
      if (Date.now() - startedAt > POLL_LIMIT_MS) {
        clearInterval(timer)
        setTimedOut(true)
        return
      }
      refresh()
    }, POLL_MS)
    return () => clearInterval(timer)
  }, [state?.status, pollRun, refresh])

  // Also resumes an unfinished check: Didit returns the same session. One under
  // review cannot be resumed, so the server says so instead.
  const start = async () => {
    setStarting(true)
    setError('')
    try {
      const { data } = await api.post('/age-verification/start/')
      if (data.verification_url) {
        window.location.href = data.verification_url
        return
      }
      setInReview(Boolean(data.in_review))
      await refresh()
    } catch (err) {
      setError(err.response?.data?.error || 'Could not start the age check. Please try again.')
    }
    setStarting(false)
  }

  const checkAgain = () => {
    setPollRun(n => n + 1)
    refresh()
  }

  const body = () => {
    if (!user) {
      return <p className="muted"><Link to="/login">Sign in</Link> to verify your age.</p>
    }
    if (!state) return error ? null : <p className="muted">Checking…</p>
    if (!state.required) {
      return <p className="muted">Nothing to do — your account can take part. <Link to="/">Go to the feed</Link>.</p>
    }
    if (state.status === 'declined') {
      return (
        <p className="muted">
          The age check was not passed, so this account can read but not take part.
          {moderation_contact
            ? <> If you think this is wrong, contact <a href={`mailto:${moderation_contact}`}>{moderation_contact}</a>.</>
            : ' If you think this is wrong, contact the site operator.'}
        </p>
      )
    }
    const pending = state.status === 'pending'
    return (
      <>
        <p className="muted">
          This site requires an age check before you can post, react, join communities
          or use private messages.
        </p>
        <p className="muted">
          The check is run by Didit, a third-party service, on its own pages. This site
          never receives your photo, ID or date of birth — only whether you passed.
        </p>
        {pending && (
          <p className="muted">
            {inReview ? 'Your check is being reviewed. There is nothing more to do for now.'
              : timedOut ? 'Still waiting for a result.' : 'Waiting for your result…'}
          </p>
        )}
        {!(pending && inReview) && (
          <button className="btn-primary full-width" onClick={start} disabled={starting}>
            {starting ? 'Opening Didit…' : pending ? 'Continue the check' : 'Verify your age'}
          </button>
        )}
        {pending && timedOut && (
          <button className="btn-ghost full-width" onClick={checkAgain}>Check again</button>
        )}
      </>
    )
  }

  return (
    <div className="auth-page">
      <div className="auth-card">
        <ShieldCheck size={32} />
        <h1>Age verification</h1>
        {error && <div className="error-msg">{error}</div>}
        {body()}
      </div>
    </div>
  )
}
