import type { TableSchema } from '../types'

interface Props {
  schema: TableSchema | null
  loading: boolean
  tableName: string
}

export function SchemaPanel({ schema, loading, tableName }: Props) {
  if (loading) {
    return <div className="p-6 text-muted text-sm">Loading schema…</div>
  }
  if (!schema) {
    return <div className="p-6 text-faint text-sm">No schema available</div>
  }

  return (
    <div className="flex flex-col h-full overflow-auto p-4">
      <div className="mb-4">
        <h2 className="text-sm font-semibold text-text font-mono">{tableName}</h2>
        {schema.primary_key && (
          <p className="text-xs text-muted mt-0.5">
            Primary key: <span className="font-mono text-primary">{schema.primary_key}</span>
          </p>
        )}
      </div>

      <table className="w-full border-collapse text-xs">
        <thead>
          <tr className="border-b border-border">
            <th className="text-left px-3 py-2 font-semibold text-muted">Column</th>
            <th className="text-left px-3 py-2 font-semibold text-muted">Type</th>
            <th className="text-left px-3 py-2 font-semibold text-muted">Nullable</th>
            <th className="text-left px-3 py-2 font-semibold text-muted">Length</th>
            <th className="text-left px-3 py-2 font-semibold text-muted">Precision</th>
            <th className="text-left px-3 py-2 font-semibold text-muted">PK</th>
          </tr>
        </thead>
        <tbody>
          {schema.columns.map((col, i) => {
            const isPk = schema.primary_key === col.name
            return (
              <tr key={col.name} className={`border-b border-border ${i % 2 === 0 ? '' : 'bg-surface/40'}`}>
                <td className="px-3 py-2 font-mono">
                  <span className={isPk ? 'text-primary font-medium' : 'text-text'}>{col.name}</span>
                </td>
                <td className="px-3 py-2 font-mono text-success">{col.type}</td>
                <td className="px-3 py-2">
                  {col.nullable ? (
                    <span className="text-faint">YES</span>
                  ) : (
                    <span className="text-muted font-medium">NO</span>
                  )}
                </td>
                <td className="px-3 py-2 text-muted font-mono">
                  {col.length != null ? col.length : <span className="text-faint">—</span>}
                </td>
                <td className="px-3 py-2 text-muted font-mono">
                  {col.precision != null
                    ? col.scale != null
                      ? `${col.precision},${col.scale}`
                      : String(col.precision)
                    : <span className="text-faint">—</span>}
                </td>
                <td className="px-3 py-2">
                  {isPk && (
                    <span className="inline-block px-1.5 py-0.5 rounded text-xs bg-primary/10 text-primary border border-primary/30 font-mono">
                      PK
                    </span>
                  )}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
