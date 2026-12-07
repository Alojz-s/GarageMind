import { apiRequest } from './client'

export interface AuditEvent {
  seq: number
  timestamp_utc: string
  actor: string
  ip: string
  action: string
  description: string
  result: 'success' | 'failure'
}

export interface AuditEventList {
  items: AuditEvent[]
  total: number
  page: number
  page_size: number
}

export interface AuditVerifyResult {
  intact: boolean
  first_invalid_seq: number | null
  message: string
}

export interface AuditFilters {
  actor: string
  action: string
  date_from: string
  date_to: string
}

export function auditQuery(filters: AuditFilters, extra: Record<string, string> = {}): string {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries({ ...filters, ...extra })) {
    if (value) params.set(key, value)
  }
  const query = params.toString()
  return query ? `?${query}` : ''
}

export function fetchAuditEvents(
  filters: AuditFilters,
  page: number,
  pageSize: number,
): Promise<AuditEventList> {
  const query = auditQuery(filters, { page: String(page), page_size: String(pageSize) })
  return apiRequest<AuditEventList>('GET', `/admin/audit/events${query}`)
}

export function auditExportUrl(filters: AuditFilters): string {
  return `/api/admin/audit/export${auditQuery(filters)}`
}

export function verifyAuditLog(): Promise<AuditVerifyResult> {
  return apiRequest<AuditVerifyResult>('POST', '/admin/audit/verify')
}
