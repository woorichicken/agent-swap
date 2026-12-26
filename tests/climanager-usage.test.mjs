import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { test } from 'node:test'
import { setTimeout as delay } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'

const manifest = () => JSON.parse(readFileSync(new URL('../climanager-plugin.json', import.meta.url), 'utf8'))

function start(t, data, script = '/bin/cat "$HOME/result"') {
  const entry = new URL('../' + manifest().server, import.meta.url)
  const dir = mkdtempSync(join(tmpdir(), 'aswap-climanager-'))
  const shell = join(dir, 'login')
  writeFileSync(shell, '#!/bin/sh\n[ "$1" = -l ] && [ "$2" = -c ] || exit 1\nexec /bin/sh -c "$3"', { mode: 0o700 })
  writeFileSync(join(dir, 'aswap'), '#!/bin/sh\necho "$@" >> "$HOME/calls"\n' + script, { mode: 0o700 })
  writeFileSync(join(dir, 'result'), JSON.stringify(data))
  const child = spawn(process.execPath, [fileURLToPath(entry)], { env: { SHELL: shell, PATH: dir, HOME: dir } })
  const closed = once(child, 'close')
  const replies = createInterface({ input: child.stdout })[Symbol.asyncIterator]()
  let stderr = ''
  child.stderr.on('data', chunk => { stderr += chunk })
  t.after(async () => {
    child.stdin.end()
    if (child.exitCode === null) child.kill()
    await closed
    rmSync(dir, { recursive: true, force: true })
    assert.equal(stderr, '')
  })
  return {
    send(id, method = 'usage.read') {
      child.stdin.write(JSON.stringify({ id, method, params: null }) + '\n')
    },
    async receive() {
      return JSON.parse((await replies.next()).value)
    },
    calls() {
      const file = join(dir, 'calls')
      return existsSync(file) ? readFileSync(file, 'utf8') : ''
    },
    async close() {
      child.stdin.end()
      assert.deepEqual(await closed, [0, null])
    },
  }
}

test('the root manifest provides only usage and requires CLI Manager 1.65', () => {
  const plugin = manifest()
  assert.equal(plugin.requires.climanager, '>=1.65.0')
  assert.deepEqual(plugin.network, [])
  assert.deepEqual(plugin.usage, { title: 'agent-swap' })
  assert.equal(plugin.panel, undefined)
  assert.equal(plugin.mentions, undefined)
})

const reset = '2035-01-10T00:00:00.000Z'
const eta = '2035-01-09T00:00:00.000Z'
const window = { usedPercent: 33, resetsAt: Date.parse(reset) / 1000 }
const sevenDay = { pct: 62, resetsAt: reset, willLastToReset: false, projectedExhaustionAt: eta }

test('only usage values survive, with service-specific windows and no whole email', { timeout: 5000 }, async t => {
  const server = start(t, {
    schemaVersion: 1,
    accounts: [
      { alias: 'team', email: 'private@example.org', active: true, usageStatus: 'ok', usage: { sevenDay } },
      { email: 'personal@example.org', lastGoodUsage: { fiveHour: { pct: 0 } }, usageStatus: 'unavailable' },
      { alias: 'x@example.org', usage: { sevenDay: { ...sevenDay, willLastToReset: true } } },
      { email: 'absent@example.org', usage: null },
    ],
    otherAgents: {
      codex: { status: 'ok', primary: { ...window, windowMinutes: 7 * 24 * 60 } },
      devin: { status: 'ok', daily: window, weekly: window },
      antigravity: { status: 'ok', quota: { groups: [
        { label: 'Group A', fiveHour: window, weekly: { remainingPercent: 79 } },
        { label: 'Group B', weekly: window },
      ] } },
      muse: { status: 'ok', allowance: { used: 12, limit: 200 } },
      byteplus: { status: 'ok', primary: window, secondary: window, monthly: window },
    },
  })
  server.send(1)
  server.send(2)
  const { id, result } = await server.receive()
  assert.equal(id, 1)
  assert.equal(new Date(result.readAt).toISOString(), result.readAt)
  assert.doesNotMatch(JSON.stringify(result), /private|personal|absent|x@example/)
  assert.deepEqual(result.services.map(s => s.name), ['Claude Code', 'Codex', 'Devin', 'Antigravity', 'Muse', 'BytePlus'])
  const [claude, codex, devin, agy, muse, byteplus] = result.services
  assert.equal(claude.agent, 'claude')
  assert.equal(claude.rows.length, 3)
  assert.deepEqual(claude.rows[0], {
    active: true, label: 'team', status: 'ok', runsOutAt: eta,
    windows: [{ label: '7d', usedPercent: 62, resetsAt: reset }],
  })
  assert.equal(claude.rows[1].label, 'pe…@example.org')
  assert.equal(claude.rows[1].status, 'unavailable')
  assert.deepEqual(claude.rows[1].windows, [{ label: '5h', usedPercent: 0, resetsAt: null }])
  assert.equal(claude.rows[2].runsOutAt, undefined)
  assert.equal(codex.agent, 'codex')
  assert.deepEqual(codex.rows, [{ windows: [{ label: '7d', usedPercent: 33, resetsAt: reset }] }])
  const labels = service => service.rows[0].windows.map(w => w.label)
  assert.deepEqual(labels(devin), ['1d', '7d'])
  assert.deepEqual(agy.rows.map(row => row.label), ['Group A', 'Group B'])
  assert.equal(agy.rows[0].windows[1].usedPercent, 100 - 79)
  assert.equal(muse.rows[0].windows[0].usedPercent, 12 / 200 * 100)
  assert.deepEqual(labels(byteplus), ['5h', '7d', '1mo'])
  assert.deepEqual(await server.receive(), { id: 2, result })
  server.send(3)
  assert.deepEqual(await server.receive(), { id: 3, result })
  assert.equal(server.calls(), 'list --json\n')
  await server.close()
})

test('no valid usage is an empty list', { timeout: 5000 }, async t => {
  const server = start(t, {
    schemaVersion: 1, accounts: [null, { usage: { sevenDay: { pct: -1 } } }],
    otherAgents: {
      codex: { status: 'unavailable', primary: window },
      devin: { status: 'ok', daily: { usedPercent: 101 } },
      muse: { status: 'ok', allowance: null, today: { requests: 40 } },
    },
  })
  server.send(4)
  assert.deepEqual((await server.receive()).result.services, [])
})

test('errors are generic and cached, unknown methods never run commands', { timeout: 5000 }, async t => {
  const server = start(t, { error: { message: 'sensitive' } }, 'echo sensitive >&2; /bin/cat "$HOME/result"')
  server.send(1, 'other')
  assert.ok((await server.receive()).error.message)
  for (const id of [2, 3]) {
    server.send(id)
    const reply = await server.receive()
    assert.equal(reply.id, id)
    assert.ok(reply.error.message)
    assert.doesNotMatch(JSON.stringify(reply), /sensitive/)
  }
  assert.equal(server.calls(), 'list --json\n')
})

test('a hung command answers before the app timeout', { timeout: 15000 }, async t => {
  const server = start(t, {}, 'exec /bin/sleep 30')
  server.send(1)
  assert.ok((await server.receive()).error.message)
  await server.close()
})

test('closing stdin stops a pending command immediately', { timeout: 3000 }, async t => {
  const server = start(t, {}, 'while printf x; do /bin/sleep 0.05; done & wait')
  server.send(1)
  while (!server.calls()) await delay(10, undefined, { signal: t.signal })
  await server.close()
})
