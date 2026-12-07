import { useCallback, useEffect, useState, type FormEvent } from 'react'
import {
  auditExportUrl,
  fetchAuditEvents,
  verifyAuditLog,
  type AuditEventList,
  type AuditFilters,
  type AuditVerifyResult,
} from '../api/audit'
import { formatApiError } from '../messages/apiErrors'
import { useAuth } from '../auth/AuthContext'
import { hasPermission } from '../auth/permissions'
import Alert from '../components/Alert'
import PageHeader from '../components/PageHeader'

const PAGE_SIZE = 50
const EMPTY_FILTERS: AuditFilters = { actor: '', action: '', date_from: '', date_to: '' }

export default function AdminAuditLogPage() {
  const { user } = useAuth()
  const [form, setForm] = useState<AuditFilters>(EMPTY_FILTERS)
  const [applied, setApplied] = useState<AuditFilters>(EMPTY_FILTERS)
  const [page, setPage] = useState(1)
  const [data, setData] = useState<AuditEventList | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [verifyResult, setVerifyResult] = useState<AuditVerifyResult | null>(null)
  const [verifying, setVerifying] = useState(false)

  const load = useCallback(() => {
    fetchAuditEvents(applied, page, PAGE_SIZE)
      .then((result) => {
        setData(result)
        setError(null)
      })
      .catch((err: unknown) => setError(formatApiError(err)))
  }, [applied, page])

  useEffect(load, [load])

  const handleApply = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setPage(1)
    setApplied(form)
  }

  const handleVerify = async () => {
    setVerifying(true)
    setVerifyResult(null)
    try {
      setVerifyResult(await verifyAuditLog())
      load() // the verification itself is logged
    } catch (err) {
      setError(formatApiError(err))
    } finally {
      setVerifying(false)
    }
  }

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1

  return (
    <>
      <PageHeader title="Audit log" subtitle="Security events, newest first." />
      <div className="app-audit">
      <form className="app-card app-form" onSubmit={handleApply}>
        <label className="app-field">
          Actor
          <input
            className="app-input"
            value={form.actor}
            onChange={(e) => setForm({ ...form, actor: e.target.value })}
          />
        </label>
        <label className="app-field">
          Action
          <input
            className="app-input"
            value={form.action}
            onChange={(e) => setForm({ ...form, action: e.target.value })}
          />
        </label>
        <label className="app-field">
          Date from
          <input
            className="app-input"
            type="date"
            value={form.date_from}
            onChange={(e) => setForm({ ...form, date_from: e.target.value })}
          />
        </label>
        <label className="app-field">
          Date to
          <input
            className="app-input"
            type="date"
            value={form.date_to}
            onChange={(e) => setForm({ ...form, date_to: e.target.value })}
          />
        </label>
        <div className="app-actions">
          <button type="submit" className="gm-btn">
            Apply filters
          </button>
          <a className="gm-btn" href={auditExportUrl(applied)} download>
            Export CSV
          </a>
          {hasPermission(user, 'settings.manage') && (
            <button type="button" className="gm-btn" onClick={handleVerify} disabled={verifying}>
              Verify integrity
            </button>
          )}
        </div>
      </form>

      {error && <Alert kind="error">{error}</Alert>}
      {verifyResult && (
        <Alert kind={verifyResult.intact ? 'info' : 'error'}>
          {verifyResult.intact
            ? 'Audit log intact'
            : `Tampering detected at entry #${verifyResult.first_invalid_seq}`}
        </Alert>
      )}

      {data && (
        <div className="app-card">
          <div className="app-table-wrap">
            <table className="app-table">
              <thead>
                <tr>
                  <th>#</th>
                  <th>Time (UTC)</th>
                  <th>Actor</th>
                  <th>IP</th>
                  <th>Action</th>
                  <th>Description</th>
                  <th>Result</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((item) => (
                  <tr key={item.seq}>
                    <td>{item.seq}</td>
                    <td>{item.timestamp_utc}</td>
                    <td>{item.actor}</td>
                    <td>{item.ip}</td>
                    <td>{item.action}</td>
                    <td>{item.description}</td>
                    <td>{item.result}</td>
                  </tr>
                ))}
                {data.items.length === 0 && (
                  <tr>
                    <td colSpan={7}>No events found.</td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          <div className="app-pager">
            <button
              type="button"
              className="app-pager__arrow"
              aria-label="Previous page"
              disabled={page <= 1}
              onClick={() => setPage(page - 1)}
            >
              ←
            </button>
            <p className="app-pager__info">
              Page {data.page} of {totalPages} ({data.total} events)
            </p>
            <button
              type="button"
              className="app-pager__arrow"
              aria-label="Next page"
              disabled={page >= totalPages}
              onClick={() => setPage(page + 1)}
            >
              →
            </button>
          </div>
        </div>
      )}
      </div>
    </>
  )
}
