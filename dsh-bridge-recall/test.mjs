import assert from 'node:assert/strict'
import { apply, buildRecallQuery, fetchRecall, formatCandidates, normalizeConfig } from './index.js'

const cfg = normalizeConfig({
  token: 'test-token',
  agents: ['workbuddy', 'trae'],
  limit: 2,
  timeoutMs: 200,
})

const userMessage = (text) => ({
  id: 'u1',
  role: 'user',
  source: { kind: 'user' },
  content: [{ type: 'text', text }],
})

// Query extraction: latest user text only, ignores plugin injections and short text.
assert.equal(buildRecallQuery([
  userMessage('旧问题'),
  { id: 'r1', role: 'user', source: { kind: 'plugin:bridge-recall' }, content: [{ type: 'text', text: '注入内容' }] },
  userMessage('跨 agent 自动召回历史方案'),
], cfg), '跨 agent 自动召回历史方案')
assert.equal(buildRecallQuery([userMessage('x')], cfg), '')
assert.equal(buildRecallQuery([userMessage('long query'), { role: 'assistant', content: [{ type: 'text', text: 'reply' }] }], cfg), 'long query')

// Injection formatting caps length and skips candidates without snippets.
const formatted = formatCandidates([
  { agent: 'trae', sessionId: 's1', title: '查询进程退出', snippets: [{ text: '有界退出方案' }] },
  { agent: 'dsh', sessionId: 's2', title: 'empty', snippets: [] },
], cfg)
assert.match(formatted, /^<bridge-recall>/)
assert.match(formatted, /\[trae\] 查询进程退出 \(s1\): 有界退出方案/)
assert.doesNotMatch(formatted, /s2/)
assert.ok(formatCandidates([], cfg) === '')
const capped = formatCandidates([{ agent: 'trae', sessionId: 's1', title: 't', snippets: [{ text: 'x'.repeat(5000) }] }], normalizeConfig({ maxChars: 300, maxSnippetChars: 100 }))
assert.ok(capped.length <= 300)

// apply(): injects once per turn, uses tail position, source kind is plugin-tagged.
let handler
const ctx = { on(event, fn) { if (event === 'agent/pre-step') handler = fn } }
apply(ctx, { ...cfg, token: 'test-token' })
assert.equal(typeof handler, 'function')

let fetchCalls = 0
let lastRequest
const originalFetch = globalThis.fetch
globalThis.fetch = async (url, init) => {
  fetchCalls += 1
  lastRequest = { url, init, body: JSON.parse(init.body) }
  return {
    ok: true,
    async json() {
      return {
        candidates: [{
          agent: 'trae', sessionId: 's1', title: '查询进程退出相关说明',
          snippets: [{ text: '有界退出：停止 watcher 后做有界收尾入库' }],
        }],
      }
    },
  }
}
try {
  const agent = { id: 'a1' }
  const baseMessages = [userMessage('跨 agent 自动召回退出收尾方案')]
  const next = async () => ({ kind: 'enter', messages: baseMessages })
  const first = await handler({ agent, turn: 1, messages: baseMessages, signal: new AbortController().signal }, next)
  assert.equal(first.kind, 'enter')
  assert.equal(first.messages.length, 2)
  const injected = first.messages[1]
  assert.equal(injected.role, 'user')
  assert.equal(injected.source.kind, 'plugin:bridge-recall')
  assert.match(injected.content[0].text, /查询进程退出相关说明/)
  assert.equal(fetchCalls, 1)
  assert.equal(lastRequest.url, cfg.url)
  assert.equal(lastRequest.init.headers.Authorization, 'Bearer test-token')
  assert.equal(lastRequest.body.text, '跨 agent 自动召回退出收尾方案')
  assert.deepEqual(lastRequest.body.agents, ['workbuddy', 'trae'])

  const second = await handler({ agent, turn: 1, messages: baseMessages, signal: new AbortController().signal }, next)
  assert.equal(second.messages.length, 1)
  assert.equal(fetchCalls, 1)

  const turn2 = await handler({ agent, turn: 2, messages: [userMessage('另一个问题')], signal: new AbortController().signal }, async () => ({ kind: 'enter', messages: [userMessage('另一个问题')] }))
  assert.equal(turn2.messages.length, 2)
  assert.equal(fetchCalls, 2)

  // Bridge failure is swallowed; the original decision is returned unchanged.
  globalThis.fetch = async () => { throw new Error('bridge down') }
  const failed = await handler({ agent, turn: 3, messages: [userMessage('桥不可用')], signal: new AbortController().signal }, async () => ({ kind: 'enter', messages: [userMessage('桥不可用')] }))
  assert.equal(failed.kind, 'enter')
  assert.equal(failed.messages.length, 1)
} finally {
  globalThis.fetch = originalFetch
}

// Missing token skips without calling fetch.
const noToken = normalizeConfig({ token: '', tokenEnv: 'MISSING_BRIDGE_TOKEN', tokenFile: '' })
let called = false
const skipped = await fetchRecall(noToken, 'query', { fetchImpl: async () => { called = true; return { ok: true, json: async () => ({ candidates: [] }) } } })
assert.equal(skipped, '')
assert.equal(called, false)

console.log('dsh-bridge-recall tests passed')
