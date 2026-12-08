import { useCallback, useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import api from '../api/client'
import { useAuth } from '../context/AuthContext'
import { useSiteSettings } from '../context/SiteSettingsContext'

/**
 * Tells a signed-in but unverified user why they cannot take part. Renders
 * nothing, and asks the server nothing, unless the operator switched the age
 * restriction on.
 */
export default function AgeVerificationBanner() {
  const { user } = useAuth()
  const { require_age_verification } = useSiteSettings()
  const { pathname } = useLocation()
  const [required, setRequired] = useState(false)

  const check = useCallback(async () => {
    if (!user || !require_age_verification) {
      setRequired(false)
      return
    }
    try {
      const { data } = await api.get('/age-verification/status/')
      setRequired(data.required)
    } catch {
      // Leave as is; any blocked request raises the event below anyway.
    }
  }, [user?.username, require_age_verification])

  useEffect(() => { check() }, [check, pathname])

  useEffect(() => {
    const show = () => setRequired(true)
    window.addEventListener('age-verification-required', show)
    window.addEventListener('age-verification-changed', check)
    return () => {
      window.removeEventListener('age-verification-required', show)
      window.removeEventListener('age-verification-changed', check)
    }
  }, [check])

  if (!user || !required || pathname === '/verify-age') return null

  return (
    <div className="age-banner" role="status">
      <span>You need to pass an age check before you can take part.</span>
      <Link to="/verify-age" className="btn-primary">Verify your age</Link>
    </div>
  )
}
