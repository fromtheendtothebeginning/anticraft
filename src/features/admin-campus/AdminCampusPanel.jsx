import { useCallback, useEffect, useState } from 'react'
import { t } from '../../i18n'
import { apiFetch } from '../../utils/api'
import './AdminCampusPanel.css'

/**
 * 「管理后台 → 校园网」面板：查看共享 EasyConnect 隧道状态，手动发起连接。
 * GET  /api/admin/campus-tunnel/status
 * POST /api/admin/campus-tunnel/connect
 * 每天 06:00–23:00 自动保持连接；其他时段可在这里手动连接；SOCKS5 端口固定 10000。
 */
export default function AdminCampusPanel() {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true)
    try {
      const res = await apiFetch('/api/admin/campus-tunnel/status')
      const body = await res.json().catch(() => null)
      if (!res.ok) {
        setErr((body && body.detail) ? String(body.detail) : t('admin.campus.loadError'))
        return
      }
      setData(body || null)
      setErr('')
    } catch {
      setErr(t('admin.campus.loadError'))
    } finally {
      if (!quiet) setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
    const timer = setInterval(() => load(true), 3000)
    return () => clearInterval(timer)
  }, [load])

  const handleConnect = async () => {
    if (busy) return
    setBusy(true)
    setErr('')
    try {
      const res = await apiFetch('/api/admin/campus-tunnel/connect', { method: 'POST' })
      const body = await res.json().catch(() => null)
      if (!res.ok) {
        setErr((body && body.detail) ? String(body.detail) : t('admin.error.operationFailed'))
        return
      }
      if (body) setData(body)
    } catch {
      setErr(t('admin.error.network'))
    } finally {
      setBusy(false)
    }
  }

  const enabled = !!(data && data.enabled && data.available)
  const status = data && data.status
  const connected = !!(data && data.connected)
  const inFlight = status === 'creating' || status === 'connecting'
  const badgeClass = connected ? 'ok' : inFlight ? 'busy' : (status === 'failed' ? 'danger' : 'muted')
  const badgeText = connected
    ? t('admin.campus.connected')
    : inFlight
      ? t('admin.campus.connecting')
      : !data
        ? t('admin.loading')
        : !data.available
          ? t('admin.campus.unavailable')
          : !data.enabled
            ? t('admin.campus.disabled')
            : status === 'failed'
              ? t('admin.campus.failed')
              : t('admin.campus.notConnected')
  const accountText = data && data.account_user_id
    ? t('admin.campus.accountValue', {
        uid: data.account_user_id,
        sid: data.account_student_masked || '—',
      })
    : t('admin.campus.noAccount')
  const configError = !!(data && data.error && (!data.available || !data.enabled))

  return (
    <div className="acn-panel">
      <div className="acn-head">
        <h2>{t('admin.campus.title')}</h2>
        <p className="acn-sub">{t('admin.campus.subtitle')}</p>
      </div>

      {err && <div className="admin-error">{err}</div>}
      {loading && !data && <div className="admin-loading">{t('admin.loading')}</div>}

      {data && (
        <div className="acn-card">
          <div className="acn-status-row">
            <span className="acn-label">{t('admin.campus.status')}</span>
            <span className={`acn-badge acn-badge-${badgeClass}`}>
              {inFlight && <span className="acn-spinner" />}
              {badgeText}
            </span>
            <button
              type="button"
              className="btn btn-primary acn-connect"
              onClick={handleConnect}
              disabled={!enabled || busy || connected || inFlight}
            >
              {busy || inFlight ? t('admin.campus.connectBtnBusy') : t('admin.campus.connect')}
            </button>
          </div>

          {configError && <p className="acn-err">{String(data.error)}</p>}

          <dl className="acn-grid">
            <div className="acn-item">
              <dt>{t('admin.campus.account')}</dt>
              <dd>{accountText}</dd>
            </div>
            <div className="acn-item">
              <dt>{t('admin.campus.socksPort')}</dt>
              <dd>{data.socks_port ?? 10000}</dd>
            </div>
            <div className="acn-item">
              <dt>{t('admin.campus.httpPort')}</dt>
              <dd>{data.http_port ?? 10001}</dd>
            </div>
            <div className="acn-item">
              <dt>{t('admin.campus.autoWindow')}</dt>
              <dd>
                {t('admin.campus.autoWindowValue')}
                {typeof data.auto_window === 'boolean' && (
                  <span className="acn-window-tag">{data.auto_window ? t('admin.campus.inWindow') : t('admin.campus.outWindow')}</span>
                )}
              </dd>
            </div>
            <div className="acn-item">
              <dt>{t('admin.campus.currentTime')}</dt>
              <dd>{data.server_time || '—'}</dd>
            </div>
            <div className="acn-item">
              <dt>{t('admin.campus.reconnects')}</dt>
              <dd>{data.reconnects ?? 0}</dd>
            </div>
          </dl>

          {data.error && !configError && (
            <p className="acn-err"><b>{t('admin.campus.lastError')}：</b>{String(data.error)}</p>
          )}

          <p className="acn-hint">{t('admin.campus.connectHint')}</p>
        </div>
      )}
    </div>
  )
}
