import assert from 'node:assert/strict'
import {
  TOOL_NAME,
  apply,
  createToolDefinition,
  ensureBridge,
  formatCandidates,
  formatToolResult,
  normalizeConfig,
  requestRecall,
  resetEnsureState,
  resolveEnsureTarget,
  resolveToken,
} from './index.js'

const cfg = normalizeConfig({
  token: 'test-token',
  agents: ['workbuddy', 'trae'],
  limit: 2,
  timeoutMs: 200,
})

// Token resolution order: explicit token > env > token file.
assert.equal(resolveToken(cfg, {}), 'test-token')
assert.equal(resolveToken(normalizeConfig({ token: '', tokenEnv: 'TEST_BRIDGE_TOKEN' }), { TEST_BRIDGE_TOKEN: 'env-token' }), 'env-token')
assert.equal(resolveToken(normalizeConfig({ token: '', tokenEnv: '', tokenFile: 'Z:/does/not/exist' }), {}), '')

// requestRecall: request shape, success, HTTP failure, network failure, missing token.
let lastRequest
const okFetch = async (url, init) => {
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
const ok = await requestRecall(cfg, '跨 agent 自动召回退出收尾方案', { fetchImpl: okFetch })
assert.equal(ok.ok, true)
assert.equal(ok.candidates.length, 1)
assert.equal(lastRequest.url, cfg.url)
assert.equal(lastRequest.init.headers.Authorization, 'Bearer test-token')
assert.equal(lastRequest.body.text, '跨 agent 自动召回退出收尾方案')
assert.deepEqual(lastRequest.body.agents, ['workbuddy', 'trae'])

const httpFail = await requestRecall(cfg, 'q', { fetchImpl: async () => ({ ok: false, status: 503 }) })
assert.deepEqual(httpFail, { ok: false, reason: 'http_503', candidates: [] })
const netFail = await requestRecall(cfg, 'q', { fetchImpl: async () => { throw new Error('bridge down') } })
assert.deepEqual(netFail, { ok: false, reason: 'network', candidates: [] })
let called = false
const noToken = normalizeConfig({ token: '', tokenEnv: 'MISSING_BRIDGE_TOKEN', tokenFile: '' })
const missing = await requestRecall(noToken, 'q', { fetchImpl: async () => { called = true; return { ok: true, json: async () => ({ candidates: [] }) } } })
assert.deepEqual(missing, { ok: false, reason: 'missing_token', candidates: [] })
assert.equal(called, false)

// Formatting and status messages.
const formatted = formatCandidates(ok.candidates, cfg)
assert.match(formatted, /^\- \[trae\] 查询进程退出相关说明 \(s1\)\n  - snippet\/no-eventSeq: 有界退出/)
assert.equal(formatCandidates([{ agent: 'dsh', sessionId: 's2', title: 'empty', snippets: [] }], cfg), '')
const capped = formatCandidates([{ agent: 'trae', sessionId: 's1', title: 't', snippets: [{ text: 'x'.repeat(5000) }] }], normalizeConfig({ maxChars: 300, maxSnippetChars: 100 }))
assert.ok(capped.length <= 300)
assert.match(formatToolResult(ok, cfg), /仅供背景参考/)
assert.equal(formatToolResult({ ok: true, candidates: [] }, cfg), '未找到相关的历史会话片段。')
assert.match(formatToolResult(missing, cfg), /未配置 token/)
assert.match(formatToolResult(netFail, cfg), /不可用或返回错误/)
assert.match(formatToolResult(netFail, cfg), /network/)
assert.match(formatToolResult({ ok: false, reason: 'http_401', candidates: [] }, cfg), /HTTP 401/)

// E5: candidate output carries provenance, time, confidence and truncation notes.
const rich = formatCandidates([{ agent: 'trae', sessionId: 's1', title: null, fidelity: 'summary', updatedAt: '2027-01-01T00:00:00Z', confidence: 'high', rankScore: 0.0312,
  snippets: [{ eventSeq: 'm1', role: 'assistant', text: '完整的一句话。' }] }], normalizeConfig({ maxChars: 1600, maxSnippetChars: 240 }))
assert.match(rich, /\(无标题\)/)
assert.match(rich, /fidelity=summary/)
assert.match(rich, /updated=2027-01-01T00:00:00Z/)
assert.match(rich, /confidence=high/)
assert.match(rich, /eventSeq=m1 role=assistant: 完整的一句话/)
const warned = formatToolResult({ ok: true, candidates: [], warnings: ['low_confidence'], searchDegraded: true, databaseStale: true, staleHint: 'old', redacted: true,
  coverage: { records: 100, searchableSessions: 85, unreadable: 14 } }, cfg)
assert.match(warned, /低置信/)
assert.match(warned, /搜索索引已降级/)
assert.match(warned, /历史库已过期/)
assert.match(warned, /已脱敏/)
assert.match(warned, /85\/100 可检索/)

// B3/E6: defaults include DSH and redact by default.
const defaults = normalizeConfig({})
assert.deepEqual(defaults.agents, ['dsh', 'workbuddy', 'trae'])
assert.equal(defaults.redact, true)
assert.equal(defaults.timeoutMs, 8000)
assert.deepEqual(normalizeConfig({ redact: false }).redact, false)

// Self-recall: request carries the current DSH session exclusion.
{
  const exCalls = []
  const exFetch = async (url, init) => {
    exCalls.push(JSON.parse(init.body))
    return { ok: true, json: async () => ({ candidates: [] }) }
  }
  await requestRecall(cfg, 'q', { fetchImpl: exFetch, excludeSession: { agent: 'dsh', sessionId: 'session-abc' } })
  assert.deepEqual(exCalls[0].excludeSession, { agent: 'dsh', sessionId: 'session-abc' })
}

// apply(): registers the on-demand tool and does not install an automatic pre-step hook.
let registered
let hookCalled = false
const ctx = {
  tools: { register(def) { registered = def } },
  on() { hookCalled = true },
}
apply(ctx, { token: 'test-token', agents: ['workbuddy', 'trae'], limit: 2, timeoutMs: 200 })
assert.equal(hookCalled, false)
assert.equal(registered.name, TOOL_NAME)
assert.equal(registered.parameters.required[0], 'query')
assert.equal(typeof registered.execute, 'function')
assert.equal(typeof registered.output.render, 'function')
assert.deepEqual(registered.output.render({}, 'text'), [{ type: 'text', text: 'text' }])

const originalFetch = globalThis.fetch
globalThis.fetch = okFetch
try {
  const text = await registered.execute({ query: '跨 agent 自动召回退出收尾方案' }, { signal: new AbortController().signal })
  assert.match(text, /查询进程退出相关说明/)
  assert.match(text, /仅供背景参考/)
  assert.equal(lastRequest.body.text, '跨 agent 自动召回退出收尾方案')
  assert.equal(lastRequest.body.excludeSession, undefined)

  // The real exec context exposes the current Agent id: exclude self for DSH.
  await registered.execute({ query: '带会话排除的问题' }, { signal: new AbortController().signal, agent: { id: 'session-current-123' } })
  assert.deepEqual(lastRequest.body.excludeSession, { agent: 'dsh', sessionId: 'session-current-123' })

  const override = await registered.execute({ query: '另一个问题', agents: ['dsh'], limit: 5, maxSnippetChars: 120, redact: true }, { signal: new AbortController().signal })
  assert.match(override, /仅供背景参考/)
  assert.deepEqual(lastRequest.body.agents, ['dsh'])
  assert.equal(lastRequest.body.limit, 5)
  assert.equal(lastRequest.body.maxSnippetChars, 120)
  assert.equal(lastRequest.body.redact, true)

  assert.equal(await registered.execute({ query: '   ' }, { signal: new AbortController().signal }), 'query 不能为空。')
} finally {
  globalThis.fetch = originalFetch
}

// Disabled config registers nothing; missing tools service is a no-op.
let registeredDisabled = false
apply({ tools: { register() { registeredDisabled = true } } }, { enabled: false })
assert.equal(registeredDisabled, false)
apply({}, { enabled: true })

// createToolDefinition exposes a stable name.
assert.equal(createToolDefinition(cfg).name, 'bridge_recall')

// P2: ensure runs before the first call and a network failure is retried once.
{
  const ensureCfg = normalizeConfig({ token: 'test-token', ensureTimeoutMs: 500, ensureCooldownMs: 0 })
  const target = resolveEnsureTarget(ensureCfg, { FUNCTION_BRIDGE_REPO: 'R:/repo' })
  assert.equal(target.repo, 'R:/repo')
  assert.ok(target.python.includes('.venv'))

  // Disabled / cooldown / missing python paths never throw.
  assert.equal(ensureBridge(normalizeConfig({ ensureEnabled: false })).reason, 'disabled')
  resetEnsureState()
  const missing = ensureBridge(normalizeConfig({ pythonPath: 'Z:/nope/python.exe' }), { env: {} })
  assert.equal(missing.reason, 'python_missing')

  // Spawn is invoked with the client ensure command; exit code maps to ok.
  resetEnsureState()
  const calls = []
  const fakeSpawn = (python, argv, opts) => {
    calls.push({ python, argv, opts })
    return { status: 0, stdout: '{"result":"ready","started":true}' }
  }
  const okEnsure = ensureBridge(ensureCfg, { spawn: fakeSpawn, env: {}, force: true })
  assert.equal(okEnsure.ok, true)
  assert.deepEqual(calls[0].argv.slice(0, 4), ['-m', 'function_bridge.client', 'ensure', '--timeout'])
  assert.equal(Number(calls[0].argv[4]), 0.3)
  assert.ok(calls[0].argv.includes('--exit-when-no-agents'))
  assert.equal(calls[0].opts.env.FUNCTION_BRIDGE_TOKEN, 'test-token')
  assert.equal(calls[0].opts.windowsHide, true)

  // autoExit=false must not enable the server auto-exit flag.
  resetEnsureState()
  const calls2 = []
  const fakeSpawn2 = (python, argv, opts) => {
    calls2.push({ python, argv, opts })
    return { status: 0, stdout: '{"result":"ready","started":true}' }
  }
  ensureBridge(normalizeConfig({ token: 'test-token', autoExit: false, ensureCooldownMs: 0 }),
    { spawn: fakeSpawn2, env: {}, force: true })
  assert.equal(calls2[0].argv.includes('--exit-when-no-agents'), false)

  // Tool: first call ensures, network failure forces a second ensure and retries.
  let ensureCount = 0
  const ensureStub = (_cfg, opts = {}) => {
    ensureCount += 1
    return { ok: opts.force === true || ensureCount === 1, out: '{"result":"ready","started":true}' }
  }
  let fetchCalls = 0
  const flakyFetch = async () => {
    fetchCalls += 1
    if (fetchCalls === 1) throw new TypeError('fetch failed')
    return { ok: true, async json() { return { candidates: [] } } }
  }
  globalThis.fetch = flakyFetch
  try {
    const tool = createToolDefinition(normalizeConfig({ token: 't', ensureCooldownMs: 0 }), { ensure: ensureStub })
    const text = await tool.execute({ query: '之前的桥设计' }, {})
    assert.equal(ensureCount >= 2, true, 'ensure should run before and after the failure')
    assert.equal(fetchCalls, 2)
    assert.ok(text.includes('已自动启动'), text)
  } finally {
    globalThis.fetch = originalFetch
  }
}

console.log('dsh-bridge-recall tests passed')
