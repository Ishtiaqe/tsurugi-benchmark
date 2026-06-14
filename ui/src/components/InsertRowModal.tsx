import { useState } from 'react'
import { api } from '../api'
import type { TableSchema } from '../types'

interface Props {
  schema: TableSchema
  tableName: string
  initialValues?: Record<string, unknown>
  onSuccess: () => void
  onClose: () => void
}

function defaultFor(type: string): string {
  const t = type.toUpperCase()
  if (t.includes('INT') || t.includes('DOUBLE') || t.includes('FLOAT') || t.includes('NUMERIC') || t.includes('DECIMAL')) return ''
  if (t.includes('BOOL')) return 'false'
  return ''
}

export function InsertRowModal({ schema, tableName, initialValues, onSuccess, onClose }: Props) {
  const isEdit = !!initialValues

  const [values, setValues] = useState<Record<string, string>>(() => {
    const init: Record<string, string> = {}
    for (const col of schema.columns) {
      const v = initialValues?.[col.name]
      init[col.name] = v == null ? defaultFor(col.type) : String(v)
    }
    return init
  })

  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setSubmitting(true)
    setError(null)

    const payload: Record<string, unknown> = {}
    for (const col of schema.columns) {
      const v = values[col.name]
      if (v === '') {
        payload[col.name] = null
      } else {
        const t = col.type.toUpperCase()
        if (t.includes('INT')) {
          payload[col.name] = parseInt(v, 10)
        } else if (t.includes('DOUBLE') || t.includes('FLOAT') || t.includes('NUMERIC') || t.includes('DECIMAL')) {
          payload[col.name] = parseFloat(v)
        } else if (t.includes('BOOL')) {
          payload[col.name] = v === 'true' || v === '1'
        } else {
          payload[col.name] = v
        }
      }
    }

    try {
      if (isEdit && schema.primary_key) {
        const pkVal = String(initialValues![schema.primary_key])
        await api.updateRow(tableName, pkVal, schema.primary_key, payload)
      } else {
        await api.insertRow(tableName, payload)
      }
      onSuccess()
    } catch (e) {
      setError(String(e))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div
      className="fixed inset-0 bg-black/60 flex items-center justify-center z-50"
      onClick={e => { if (e.target === e.currentTarget) onClose() }}
    >
      <div className="bg-surface border border-border rounded-lg shadow-2xl w-full max-w-lg mx-4 flex flex-col max-h-[80vh]">
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-border shrink-0">
          <h3 className="text-sm font-semibold text-text">
            {isEdit ? `Edit row in ${tableName}` : `Insert row into ${tableName}`}
          </h3>
          <button
            onClick={onClose}
            className="text-muted hover:text-text text-lg leading-none px-1"
          >×</button>
        </div>

        {/* Form */}
        <form onSubmit={handleSubmit} className="flex flex-col overflow-hidden">
          <div className="overflow-y-auto flex-1 p-4 space-y-3">
            {schema.columns.map(col => {
              const t = col.type.toUpperCase()
              const isBool = t.includes('BOOL')
              const isPk = schema.primary_key === col.name
              return (
                <div key={col.name}>
                  <label className="block text-xs text-muted mb-1">
                    <span className="font-mono text-text">{col.name}</span>
                    <span className="ml-1.5 text-faint">{col.type}</span>
                    {isPk && (
                      <span className="ml-1.5 text-xs text-primary border border-primary/30 bg-primary/10 rounded px-1">PK</span>
                    )}
                    {!col.nullable && !isPk && (
                      <span className="ml-1.5 text-faint">required</span>
                    )}
                  </label>
                  {isBool ? (
                    <select
                      value={values[col.name]}
                      onChange={e => setValues(v => ({ ...v, [col.name]: e.target.value }))}
                      className="w-full bg-surface2 border border-border rounded px-2 py-1.5 text-xs text-text focus:outline-none focus:border-primary font-mono"
                    >
                      <option value="false">false</option>
                      <option value="true">true</option>
                    </select>
                  ) : (
                    <input
                      type="text"
                      value={values[col.name]}
                      onChange={e => setValues(v => ({ ...v, [col.name]: e.target.value }))}
                      placeholder={col.nullable ? 'NULL' : ''}
                      disabled={isEdit && isPk}
                      className="w-full bg-surface2 border border-border rounded px-2 py-1.5 text-xs text-text font-mono focus:outline-none focus:border-primary disabled:opacity-50 disabled:cursor-not-allowed"
                    />
                  )}
                </div>
              )
            })}
          </div>

          {error && (
            <div className="mx-4 mb-3 p-2 bg-error/10 border border-error/30 rounded text-error text-xs">
              {error}
            </div>
          )}

          {/* Footer */}
          <div className="flex items-center justify-end gap-2 px-4 py-3 border-t border-border shrink-0">
            <button
              type="button"
              onClick={onClose}
              className="text-xs px-3 py-1.5 rounded border border-border text-muted hover:text-text hover:bg-surface2"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="text-xs px-4 py-1.5 rounded bg-primary/10 border border-primary/30 text-primary hover:bg-primary/20 disabled:opacity-40 font-medium"
            >
              {submitting ? 'Saving…' : isEdit ? 'Save Changes' : 'Insert Row'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}
