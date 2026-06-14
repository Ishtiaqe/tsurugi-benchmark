import { useState, useRef } from 'react'
import CodeMirror from '@uiw/react-codemirror'
import { sql } from '@codemirror/lang-sql'
import { oneDark } from '@codemirror/theme-one-dark'
import { api } from '../api'
import type { SqlResult } from '../types'

const DEFAULT_SQL = 'SELECT * FROM logs LIMIT 10;'

function fmtVal(v: unknown): string {
  if (v === null || v === undefined) return 'NULL'
  return String(v)
}

export function SqlConsole() {
  const [query, setQuery] = useState(DEFAULT_SQL)
  const [result, setResult] = useState<SqlResult | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [running, setRunning] = useState(false)
  const [elapsed, setElapsed] = useState<number | null>(null)
  const startRef = useRef<number>(0)

  const run = async () => {
    const q = query.trim()
    if (!q) return
    setRunning(true)
    setError(null)
    setResult(null)
    startRef.current = performance.now()
    try {
      const res = await api.sql(q)
      setElapsed(performance.now() - startRef.current)
      setResult(res)
    } catch (e) {
      setElapsed(performance.now() - startRef.current)
      setError(String(e))
    } finally {
      setRunning(false)
    }
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault()
      run()
    }
  }

  return (
    <div className="flex flex-col h-full overflow-hidden">
      {/* Editor area */}
      <div className="flex flex-col border-b border-border" style={{ minHeight: 160, maxHeight: 320 }}>
        <div className="flex items-center justify-between px-3 py-1.5 bg-surface border-b border-border shrink-0">
          <span className="text-xs font-semibold text-muted uppercase tracking-wider">SQL Console</span>
          <div className="flex items-center gap-2">
            {elapsed != null && (
              <span className="text-xs text-faint">{elapsed.toFixed(0)} ms</span>
            )}
            <button
              onClick={run}
              disabled={running}
              className="text-xs bg-primary/10 border border-primary/30 text-primary hover:bg-primary/20 disabled:opacity-40 px-3 py-1 rounded font-medium"
              title="Run (Ctrl+Enter)"
            >
              {running ? 'Running…' : '▶ Run'}
            </button>
          </div>
        </div>
        <div className="flex-1 overflow-hidden" onKeyDown={handleKeyDown}>
          <CodeMirror
            value={query}
            onChange={setQuery}
            extensions={[sql()]}
            theme={oneDark}
            basicSetup={{
              lineNumbers: true,
              foldGutter: false,
              autocompletion: true,
              highlightActiveLine: true,
              bracketMatching: true,
            }}
            style={{ height: '100%' }}
          />
        </div>
        <div className="px-3 py-1 text-xs text-faint border-t border-border bg-surface shrink-0">
          Ctrl+Enter to run
        </div>
      </div>

      {/* Results area */}
      <div className="flex-1 overflow-auto">
        {error && (
          <div className="m-3 p-3 bg-error/10 border border-error/30 rounded text-error text-xs font-mono whitespace-pre-wrap">
            {error}
          </div>
        )}

        {result && !result.columns && (
          <div className="m-3 p-3 bg-success/10 border border-success/30 rounded text-success text-xs">
            {result.row_count != null
              ? `OK — ${result.row_count} row${result.row_count !== 1 ? 's' : ''} affected`
              : result.message ?? 'OK'}
          </div>
        )}

        {result && result.columns && result.rows && (
          <>
            <div className="px-3 py-1.5 text-xs text-faint border-b border-border bg-surface shrink-0">
              {result.row_count ?? result.rows.length} row{(result.row_count ?? result.rows.length) !== 1 ? 's' : ''} returned
            </div>
            <table className="w-full border-collapse text-xs">
              <thead className="sticky top-0 bg-surface z-10">
                <tr className="border-b border-border">
                  {result.columns.map(c => (
                    <th
                      key={c}
                      className="text-left px-3 py-2 font-mono font-medium text-muted whitespace-nowrap border-r border-border last:border-r-0"
                    >
                      {c}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {result.rows.map((row, ri) => (
                  <tr
                    key={ri}
                    className={`border-b border-border hover:bg-surface2 ${ri % 2 === 0 ? '' : 'bg-surface/40'}`}
                  >
                    {row.map((cell, ci) => (
                      <td
                        key={ci}
                        className="px-3 py-1.5 font-mono text-text border-r border-border last:border-r-0 max-w-xs overflow-hidden text-ellipsis whitespace-nowrap"
                        style={{ maxWidth: 300 }}
                        title={fmtVal(cell)}
                      >
                        {cell === null || cell === undefined ? (
                          <span className="text-faint italic">NULL</span>
                        ) : (
                          fmtVal(cell)
                        )}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        )}

        {!result && !error && !running && (
          <div className="flex items-center justify-center h-full text-faint text-sm">
            Run a query to see results
          </div>
        )}
      </div>
    </div>
  )
}
