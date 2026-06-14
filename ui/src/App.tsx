import { useEffect, useState, useCallback } from 'react'
import { api } from './api'
import type { TableSummary, TableSchema } from './types'
import { Header } from './components/Header'
import { Sidebar } from './components/Sidebar'
import { DataGrid } from './components/DataGrid'
import { SchemaPanel } from './components/SchemaPanel'
import { SqlConsole } from './components/SqlConsole'

type Tab = 'data' | 'schema' | 'sql'

export default function App() {
  const [connected, setConnected] = useState(false)
  const [tables, setTables] = useState<TableSummary[]>([])
  const [tablesLoading, setTablesLoading] = useState(false)
  const [selectedTable, setSelectedTable] = useState<string | null>(null)
  const [schema, setSchema] = useState<TableSchema | null>(null)
  const [schemaLoading, setSchemaLoading] = useState(false)
  const [activeTab, setActiveTab] = useState<Tab>('data')

  const loadTables = useCallback(async () => {
    setTablesLoading(true)
    try {
      const [health, list] = await Promise.all([api.health(), api.tables()])
      setConnected(health.connected)
      setTables(list)
      if (list.length > 0 && !selectedTable) {
        setSelectedTable(list[0].name)
      }
    } catch {
      setConnected(false)
    } finally {
      setTablesLoading(false)
    }
  }, [selectedTable])

  useEffect(() => {
    loadTables()
    const id = setInterval(() => {
      api.health().then(h => setConnected(h.connected)).catch(() => setConnected(false))
    }, 10_000)
    return () => clearInterval(id)
  }, [loadTables])

  useEffect(() => {
    if (!selectedTable) return
    setSchema(null)
    setSchemaLoading(true)
    api.schema(selectedTable)
      .then(s => setSchema(s))
      .catch(() => setSchema(null))
      .finally(() => setSchemaLoading(false))
  }, [selectedTable])

  const handleSelectTable = (name: string) => {
    setSelectedTable(name)
    if (activeTab === 'sql') setActiveTab('data')
  }

  const TAB_CLASSES = (t: Tab) =>
    `px-4 py-2 text-xs font-medium border-b-2 transition-colors ${
      activeTab === t
        ? 'border-primary text-primary'
        : 'border-transparent text-muted hover:text-text hover:border-border'
    }`

  return (
    <div className="flex flex-col h-screen bg-bg overflow-hidden">
      <Header connected={connected} onRefresh={loadTables} />

      <div className="flex flex-1 overflow-hidden">
        <Sidebar
          tables={tables}
          selected={selectedTable}
          loading={tablesLoading}
          onSelect={handleSelectTable}
        />

        <main className="flex flex-col flex-1 overflow-hidden">
          {/* Tab bar */}
          <div className="flex border-b border-border bg-surface shrink-0 px-2">
            <button className={TAB_CLASSES('data')} onClick={() => setActiveTab('data')}>
              Data
            </button>
            <button className={TAB_CLASSES('schema')} onClick={() => setActiveTab('schema')}>
              Schema
            </button>
            <button className={TAB_CLASSES('sql')} onClick={() => setActiveTab('sql')}>
              SQL Console
            </button>
            {selectedTable && activeTab !== 'sql' && (
              <span className="flex items-center ml-3 text-xs text-faint font-mono">
                {selectedTable}
              </span>
            )}
          </div>

          {/* Tab content */}
          <div className="flex-1 overflow-hidden">
            {activeTab === 'data' && (
              <>
                {selectedTable ? (
                  <DataGrid
                    key={selectedTable}
                    tableName={selectedTable}
                    schema={schema}
                    onRowsChange={loadTables}
                  />
                ) : (
                  <div className="flex items-center justify-center h-full text-faint text-sm">
                    Select a table from the sidebar
                  </div>
                )}
              </>
            )}

            {activeTab === 'schema' && (
              <>
                {selectedTable ? (
                  <SchemaPanel
                    key={selectedTable}
                    schema={schema}
                    loading={schemaLoading}
                    tableName={selectedTable}
                  />
                ) : (
                  <div className="flex items-center justify-center h-full text-faint text-sm">
                    Select a table from the sidebar
                  </div>
                )}
              </>
            )}

            {activeTab === 'sql' && <SqlConsole />}
          </div>
        </main>
      </div>
    </div>
  )
}
