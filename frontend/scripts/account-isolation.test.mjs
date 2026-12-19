import assert from 'node:assert/strict'
import path from 'node:path'
import { after, test } from 'node:test'
import { createServer } from 'vite'

const root = path.resolve(import.meta.dirname, '..')
const server = await createServer({
  root, configFile: false, envDir: false,
  resolve: { alias: { '@': path.join(root, 'src') } },
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
})
after(() => server.close())
let saved = JSON.stringify({ state: { autoSend: true, sidebarCollapsed: true }, version: 0 })
globalThis.window = { localStorage: { getItem: () => saved, setItem: (_, value) => { saved = value } } }
const { api } = await server.ssrLoadModule('/src/lib/api.ts')
api.switchAccount = async () => { throw new Error('offline') }
const { useAppStore } = await server.ssrLoadModule('/src/stores/useAppStore.ts')
const state = useAppStore.getState
const accounts = [{ id: 'a' }, { id: 'b' }]

test('legacy global preferences cannot arm auto-send', () => {
  assert.equal(state().sidebarCollapsed, true)
  assert.equal(state().autoSend, false)
})

test('switching accounts disarms auto-send even when loading fails', async () => {
  state().setAccounts(accounts, 'a')
  state().setAutoSend(true)
  await state().setActiveAccount('b')
  assert.equal(state().autoSend, false)
})

test('account list refresh with a new selection clears private data', () => {
  state().setAccounts(accounts, 'a')
  state().setMessages([{ content: 'private' }])
  state().setAccounts(accounts, 'b')
  assert.deepEqual(state().messages, [])
})
