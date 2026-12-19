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
const { api, ApiError, normalizeChatSessionDetail, normalizeChatTurnResponse } = await server.ssrLoadModule('/src/lib/api.ts')
const { useDraftState } = await server.ssrLoadModule('/src/hooks/useDraftState.ts')
const { useToastStore } = await server.ssrLoadModule('/src/stores/useToastStore.ts')
const state = useDraftState.getState
after(async () => {
  state().reset()
  useToastStore.getState().clear()
  await server.close()
})

const card = { card_id: 'card', draft_id: 'draft', to: ['reader@example.com'], body: 'Hello', status: 'PENDING_REVIEW' }

test('a live response claiming an empty draft reports failure and exposes no draft', () => {
  const response = normalizeChatTurnResponse({ status: 'PENDING_REVIEW', draft_card: { ...card, body: '   ' } })
  assert.equal(response.status, 'ERROR')
  assert.equal(response.draft_card, null)
  assert.match(response.assistant_message, /try asking again/i)
})

test('legacy phantom drafts are removed from history while persisted drafts keep their endpoint ID', () => {
  const detail = normalizeChatSessionDetail({
    draft_cards: [card, { ...card, card_id: 'legacy', draft_id: null, body: '' }],
    messages: [
      { metadata: { card_id: 'legacy' }, content: 'Drafted an email' },
      { metadata: { card_id: 'card' }, content: 'Drafted another email' },
    ],
  })
  assert.deepEqual(detail.drafts.map((draft) => draft.id), ['draft'])
  assert.equal(detail.messages[0].draftId, null)
  assert.match(detail.messages[0].content, /try asking again/i)
  assert.equal(detail.messages[1].draftId, 'draft')
})

test('an erased body cannot start a send or retry countdown', () => {
  const draft = normalizeChatTurnResponse({ status: 'PENDING_REVIEW', draft_card: { ...card, status: 'FAILED' } }).draft_card
  state().ingestTurnDraft(draft, 'session', 'account')
  state().update('draft', { body: '  ' })
  state().retry('draft')
  assert.equal(state().drafts.draft.status, 'failed')
  state().startCountdown('draft')
  assert.equal(state().drafts.draft.status, 'failed')
})

test('refine surfaces a recovery action when the draft is missing', async () => {
  api.tweakDraft = async () => { throw new ApiError('Pending draft not found', 404) }
  const draft = normalizeChatTurnResponse({ status: 'PENDING_REVIEW', draft_card: card }).draft_card
  state().reset()
  state().ingestTurnDraft(draft, 'session', 'account')
  assert.equal(await state().refine('draft', 'Shorter'), false)
  assert.match(useToastStore.getState().toasts.at(-1).message, /ask again/i)
  assert.equal(state().drafts.draft.body, 'Hello')
})

test('a discard 404 explains how to recover and preserves copyable draft content', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(
    JSON.stringify({ detail: 'Staged draft not found for this account.' }), { status: 404 },
  ))
  const draft = normalizeChatTurnResponse({ status: 'PENDING_REVIEW', draft_card: card }).draft_card
  state().reset()
  state().ingestTurnDraft(draft, 'session', 'account')
  await state().discard('draft')
  assert.equal(fetch.mock.calls.length, 1)
  assert.equal(fetch.mock.calls[0].arguments[1].method, 'DELETE')
  assert.match(useToastStore.getState().toasts.at(-1).message, /ask again/i)
  assert.equal(state().drafts.draft.body, 'Hello')
})
