export interface TableSummary {
  name: string
  row_count: number
}

export interface ColumnInfo {
  name: string
  type: string
  nullable: boolean
  length: number | null
  precision: number | null
  scale: number | null
  primary_key: boolean
}

export interface TableSchema {
  table: string
  columns: ColumnInfo[]
  primary_key: string | null
}

export interface RowsResult {
  columns: string[]
  rows: unknown[][]
  total: number
  page: number
  page_size: number
}

export interface SqlResult {
  columns: string[]
  rows: unknown[][]
  row_count: number
  elapsed_ms: number
  error: string | null
  message?: string
}

export interface HealthResult {
  connected: boolean
  error?: string
}

export type SortDir = 'asc' | 'desc'

export interface SortState {
  col: string
  dir: SortDir
}
