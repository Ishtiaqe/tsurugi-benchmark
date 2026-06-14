import type { TableSummary } from '../types'

interface Props {
  tables: TableSummary[]
  selected: string | null
  loading: boolean
  onSelect: (name: string) => void
}

function fmt(n: number) {
  if (n < 0) return '—'
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + 'M'
  if (n >= 1_000) return (n / 1_000).toFixed(1) + 'K'
  return String(n)
}

export function Sidebar({ tables, selected, loading, onSelect }: Props) {
  return (
    <aside className="w-56 shrink-0 bg-surface border-r border-border flex flex-col overflow-hidden">
      <div className="px-3 py-2 border-b border-border">
        <span className="text-xs font-semibold text-muted uppercase tracking-wider">Tables</span>
        {loading && <span className="text-xs text-faint ml-2">loading…</span>}
      </div>

      <div className="overflow-y-auto flex-1 py-1">
        {tables.length === 0 && !loading && (
          <div className="px-3 py-4 text-xs text-faint">No tables found</div>
        )}
        {tables.map(t => (
          <button
            key={t.name}
            onClick={() => onSelect(t.name)}
            className={`w-full text-left px-3 py-1.5 flex items-center justify-between group transition-colors ${
              selected === t.name
                ? 'bg-primary/10 text-primary'
                : 'text-text hover:bg-surface2'
            }`}
          >
            <div className="flex items-center gap-1.5 min-w-0">
              <span className="text-faint text-xs shrink-0">▤</span>
              <span className="truncate text-xs font-mono">{t.name}</span>
            </div>
            <span className="text-xs text-faint ml-2 shrink-0">{fmt(t.row_count)}</span>
          </button>
        ))}
      </div>
    </aside>
  )
}
