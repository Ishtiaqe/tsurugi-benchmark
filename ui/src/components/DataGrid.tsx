import { useEffect, useState, useCallback } from 'react'
import {
  useReactTable,
  getCoreRowModel,
  flexRender,
  createColumnHelper,
  type SortingState,
  type PaginationState,
} from '@tanstack/react-table'
import { api } from '../api'
import type { TableSchema } from '../types'
import { InsertRowModal } from './InsertRowModal'

interface Props {
  tableName: string
  schema: TableSchema | null
  onRowsChange?: () => void
}

function truncate(v: unknown, max = 60): string {
  if (v === null || v === undefined) return 'NULL'
  const s = String(v)
  return s.length > max ? s.slice(0, max) + '…' : s
}

function fmtCell(v: unknown): string {
  if (v === null || v === undefined) return 'NULL'
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : v.toFixed(4).replace(/\.?0+$/, '')
  return String(v)
}

const PAGE_SIZES = [25, 50, 100, 250]

export function DataGrid({ tableName, schema, onRowsChange }: Props) {
  const [rows, setRows] = useState<Record<string, unknown>[]>([])
  const [columns, setColumns] = useState<string[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [sorting, setSorting] = useState<SortingState>([])
  const [pagination, setPagination] = useState<PaginationState>({ pageIndex: 0, pageSize: 50 })
  const [filterCol, setFilterCol] = useState<string>('')
  const [filterVal, setFilterVal] = useState('')
  const [showInsert, setShowInsert] = useState(false)
  const [editRow, setEditRow] = useState<Record<string, unknown> | null>(null)

  const pkCol = schema?.primary_key ?? null

  const fetchRows = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const sort = sorting[0]
      const res = await api.rows(
        tableName,
        pagination.pageIndex + 1,
        pagination.pageSize,
        sort?.id,
        sort ? (sort.desc ? 'desc' : 'asc') : undefined,
        filterCol || undefined,
        filterVal || undefined,
      )
      setColumns(res.columns)
      setRows(res.rows.map(r => Object.fromEntries(res.columns.map((c, i) => [c, r[i]]))))
      setTotal(res.total)
    } catch (e) {
      setError(String(e))
    } finally {
      setLoading(false)
    }
  }, [tableName, pagination.pageIndex, pagination.pageSize, sorting, filterCol, filterVal])

  useEffect(() => {
    setPagination(p => ({ ...p, pageIndex: 0 }))
  }, [tableName, filterCol, filterVal, sorting])

  useEffect(() => {
    fetchRows()
  }, [fetchRows])

  const handleDelete = async (row: Record<string, unknown>) => {
    if (!pkCol) return
    const pkVal = String(row[pkCol])
    if (!confirm(`Delete row where ${pkCol} = "${truncate(pkVal, 40)}"?`)) return
    try {
      await api.deleteRow(tableName, pkVal, pkCol)
      fetchRows()
      onRowsChange?.()
    } catch (e) {
      alert(`Delete failed: ${e}`)
    }
  }

  const handleInsertSuccess = () => {
    setShowInsert(false)
    setEditRow(null)
    fetchRows()
    onRowsChange?.()
  }

  const colHelper = createColumnHelper<Record<string, unknown>>()

  const colDefs = columns.map(c =>
    colHelper.accessor(c, {
      id: c,
      header: c,
      cell: info => {
        const v = info.getValue()
        if (v === null || v === undefined) {
          return <span className="text-faint italic">NULL</span>
        }
        return <span title={String(v)}>{truncate(fmtCell(v))}</span>
      },
      enableSorting: true,
    })
  )

  const table = useReactTable({
    data: rows,
    columns: colDefs,
    getCoreRowModel: getCoreRowModel(),
    manualSorting: true,
    manualPagination: true,
    rowCount: total,
    state: { sorting, pagination },
    onSortingChange: setSorting,
    onPaginationChange: setPagination,
  })

  const pageCount = Math.ceil(total / pagination.pageSize)
  const pageIndex = pagination.pageIndex

  return (
    <div className="flex flex-col h-full overflow-hidden">
      {/* Toolbar */}
      <div className="flex items-center gap-2 px-3 py-2 border-b border-border bg-surface shrink-0 flex-wrap">
        <select
          value={filterCol}
          onChange={e => { setFilterCol(e.target.value); setFilterVal('') }}
          className="bg-surface2 border border-border rounded px-2 py-1 text-xs text-text focus:outline-none focus:border-primary"
        >
          <option value="">Filter column…</option>
          {columns.map(c => <option key={c} value={c}>{c}</option>)}
        </select>
        {filterCol && (
          <input
            type="text"
            placeholder={`Search ${filterCol}…`}
            value={filterVal}
            onChange={e => setFilterVal(e.target.value)}
            className="bg-surface2 border border-border rounded px-2 py-1 text-xs text-text focus:outline-none focus:border-primary w-48"
          />
        )}
        {(filterCol || filterVal) && (
          <button
            onClick={() => { setFilterCol(''); setFilterVal('') }}
            className="text-xs text-muted hover:text-error px-1"
          >✕ Clear</button>
        )}
        <div className="flex-1" />
        <span className="text-xs text-muted">
          {total.toLocaleString()} row{total !== 1 ? 's' : ''}
        </span>
        <button
          onClick={() => fetchRows()}
          className="text-xs text-muted hover:text-text px-2 py-1 rounded hover:bg-surface2"
          title="Refresh"
        >↻</button>
        {schema && (
          <button
            onClick={() => { setEditRow(null); setShowInsert(true) }}
            className="text-xs bg-primary/10 border border-primary/30 text-primary hover:bg-primary/20 px-3 py-1 rounded"
          >+ Insert Row</button>
        )}
      </div>

      {/* Table */}
      <div className="flex-1 overflow-auto">
        {error && (
          <div className="m-3 p-3 bg-error/10 border border-error/30 rounded text-error text-xs">{error}</div>
        )}
        <table className="w-full border-collapse text-xs">
          <thead className="sticky top-0 bg-surface z-10">
            {table.getHeaderGroups().map(hg => (
              <tr key={hg.id} className="border-b border-border">
                {hg.headers.map(header => {
                  const isSorted = header.column.getIsSorted()
                  return (
                    <th
                      key={header.id}
                      onClick={header.column.getToggleSortingHandler()}
                      className="text-left px-3 py-2 font-medium text-muted cursor-pointer select-none whitespace-nowrap hover:text-text border-r border-border last:border-r-0 group"
                    >
                      <div className="flex items-center gap-1">
                        <span className="font-mono">{header.column.id}</span>
                        <span className="text-faint group-hover:text-muted">
                          {isSorted === 'asc' ? ' ↑' : isSorted === 'desc' ? ' ↓' : ' ↕'}
                        </span>
                      </div>
                    </th>
                  )
                })}
                <th className="px-2 py-2 w-16 text-center text-muted border-l border-border">
                  Actions
                </th>
              </tr>
            ))}
          </thead>
          <tbody>
            {loading && rows.length === 0 && (
              <tr>
                <td colSpan={columns.length + 1} className="text-center py-8 text-muted">
                  Loading…
                </td>
              </tr>
            )}
            {!loading && rows.length === 0 && (
              <tr>
                <td colSpan={columns.length + 1} className="text-center py-8 text-faint">
                  No rows
                </td>
              </tr>
            )}
            {table.getRowModel().rows.map((row, ri) => (
              <tr
                key={row.id}
                className={`border-b border-border hover:bg-surface2 group ${ri % 2 === 0 ? '' : 'bg-surface/40'}`}
              >
                {row.getVisibleCells().map(cell => (
                  <td
                    key={cell.id}
                    className="px-3 py-1.5 text-text border-r border-border last:border-r-0 font-mono max-w-xs overflow-hidden text-ellipsis whitespace-nowrap"
                    style={{ maxWidth: 280 }}
                  >
                    {flexRender(cell.column.columnDef.cell, cell.getContext())}
                  </td>
                ))}
                <td className="px-2 py-1.5 border-l border-border text-center">
                  <div className="flex items-center justify-center gap-1 opacity-0 group-hover:opacity-100">
                    {pkCol && (
                      <button
                        onClick={() => setEditRow(row.original)}
                        className="text-muted hover:text-primary text-xs px-1"
                        title="Edit"
                      >✎</button>
                    )}
                    {pkCol && (
                      <button
                        onClick={() => handleDelete(row.original)}
                        className="text-muted hover:text-error text-xs px-1"
                        title="Delete"
                      >✕</button>
                    )}
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {loading && rows.length > 0 && (
          <div className="text-xs text-muted text-center py-1">Refreshing…</div>
        )}
      </div>

      {/* Pagination */}
      <div className="flex items-center justify-between px-3 py-2 border-t border-border bg-surface shrink-0">
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted">Rows per page:</span>
          <select
            value={pagination.pageSize}
            onChange={e => setPagination(p => ({ ...p, pageSize: Number(e.target.value), pageIndex: 0 }))}
            className="bg-surface2 border border-border rounded px-1.5 py-0.5 text-xs text-text focus:outline-none"
          >
            {PAGE_SIZES.map(n => <option key={n} value={n}>{n}</option>)}
          </select>
        </div>
        <div className="flex items-center gap-1">
          <button onClick={() => setPagination(p => ({ ...p, pageIndex: 0 }))} disabled={pageIndex === 0}
            className="px-1.5 py-0.5 text-xs rounded hover:bg-surface2 disabled:opacity-30 text-muted">«</button>
          <button onClick={() => setPagination(p => ({ ...p, pageIndex: p.pageIndex - 1 }))} disabled={pageIndex === 0}
            className="px-2 py-0.5 text-xs rounded hover:bg-surface2 disabled:opacity-30 text-muted">‹</button>
          <span className="text-xs text-muted px-2">
            Page {pageIndex + 1} of {pageCount || 1}
          </span>
          <button onClick={() => setPagination(p => ({ ...p, pageIndex: p.pageIndex + 1 }))} disabled={pageIndex >= pageCount - 1}
            className="px-2 py-0.5 text-xs rounded hover:bg-surface2 disabled:opacity-30 text-muted">›</button>
          <button onClick={() => setPagination(p => ({ ...p, pageIndex: pageCount - 1 }))} disabled={pageIndex >= pageCount - 1}
            className="px-1.5 py-0.5 text-xs rounded hover:bg-surface2 disabled:opacity-30 text-muted">»</button>
        </div>
        <span className="text-xs text-faint">
          {(pageIndex * pagination.pageSize + 1).toLocaleString()}–
          {Math.min((pageIndex + 1) * pagination.pageSize, total).toLocaleString()}
          {' '}of {total.toLocaleString()}
        </span>
      </div>

      {/* Insert / Edit modal */}
      {(showInsert || editRow) && schema && (
        <InsertRowModal
          schema={schema}
          tableName={tableName}
          initialValues={editRow ?? undefined}
          onSuccess={handleInsertSuccess}
          onClose={() => { setShowInsert(false); setEditRow(null) }}
        />
      )}
    </div>
  )
}
