interface Props {
  connected: boolean
  onRefresh: () => void
}

export function Header({ connected, onRefresh }: Props) {
  return (
    <header className="flex items-center justify-between px-4 h-11 border-b border-border bg-surface shrink-0">
      <div className="flex items-center gap-2">
        <span className="text-base">🐉</span>
        <span className="font-semibold text-text tracking-wide">Tsurugi Manager</span>
      </div>
      <div className="flex items-center gap-3">
        <button
          onClick={onRefresh}
          className="text-muted hover:text-text transition-colors text-xs px-2 py-1 rounded hover:bg-surface2"
          title="Refresh tables"
        >
          ↻ Refresh
        </button>
        <div className="flex items-center gap-1.5">
          <span
            className={`w-2 h-2 rounded-full ${connected ? 'bg-success' : 'bg-error'}`}
            style={{ boxShadow: connected ? '0 0 6px #3fb950' : '0 0 6px #f85149' }}
          />
          <span className={`text-xs ${connected ? 'text-success' : 'text-error'}`}>
            {connected ? 'Connected' : 'Disconnected'}
          </span>
        </div>
      </div>
    </header>
  )
}
