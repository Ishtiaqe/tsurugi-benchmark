import type {
  HealthResult, TableSummary, TableSchema,
  RowsResult, SqlResult, SortDir,
} from './types'

const BASE = '/api'

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  params?: Record<string, string | number | undefined>,
): Promise<T> {
  let url = BASE + path
  if (params) {
    const qs = Object.entries(params)
      .filter(([, v]) => v !== undefined && v !== null)
      .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`)
      .join('&')
    if (qs) url += '?' + qs
  }
  const res = await fetch(url, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }))
    throw new Error(err.detail ?? res.statusText)
  }
  return res.json() as Promise<T>
}

export const api = {
  health: () => req<HealthResult>('GET', '/health'),

  tables: () => req<TableSummary[]>('GET', '/tables'),

  schema: (table: string) =>
    req<TableSchema>('GET', `/tables/${encodeURIComponent(table)}/schema`),

  rows: (
    table: string,
    page: number,
    pageSize: number,
    sortCol?: string,
    sortDir?: SortDir,
    filterCol?: string,
    filterVal?: string,
  ) =>
    req<RowsResult>('GET', `/tables/${encodeURIComponent(table)}/rows`, undefined, {
      page,
      page_size: pageSize,
      sort_col: sortCol,
      sort_dir: sortDir,
      filter_col: filterCol,
      filter_val: filterVal,
    }),

  insertRow: (table: string, values: Record<string, unknown>) =>
    req<{ success: boolean }>('POST', `/tables/${encodeURIComponent(table)}/rows`, { values }),

  updateRow: (table: string, pkValue: string, pkCol: string, values: Record<string, unknown>) =>
    req<{ success: boolean }>(
      'PUT',
      `/tables/${encodeURIComponent(table)}/rows/${encodeURIComponent(pkValue)}`,
      { values },
      { pk_col: pkCol },
    ),

  deleteRow: (table: string, pkValue: string, pkCol: string) =>
    req<{ success: boolean }>(
      'DELETE',
      `/tables/${encodeURIComponent(table)}/rows/${encodeURIComponent(pkValue)}`,
      undefined,
      { pk_col: pkCol },
    ),

  sql: (sql: string) => req<SqlResult>('POST', '/sql', { sql }),
}
