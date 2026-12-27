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

function start(t, data, script = '/bin/cat "$HOME/result"', args = [], clock = false) {
  const entry = new URL('../' + manifest().server, import.meta.url)
  const dir = mkdtempSync(join(tmpdir(), 'aswap-climanager-'))
  const shell = join(dir, 'login')
  writeFileSync(shell, '#!/bin/sh\n[ "$1" = -l ] && [ "$2" = -c ] || exit 1\nexec /bin/sh -c "$3"', { mode: 0o700 })
  writeFileSync(join(dir, 'aswap'), '#!/bin/sh\necho "$@" >> "$HOME/calls"\n' + script, { mode: 0o700 })
  writeFileSync(join(dir, 'result'), JSON.stringify(data))
  const env = { SHELL: shell, PATH: dir, HOME: dir, NODE: process.execPath }
  if (clock) {
    const setup = join(dir, 'clock.cjs')
    writeFileSync(setup, `
      const { readFileSync } = require('node:fs')
      global.Date = class extends Date {
        static now() { return Number(readFileSync(process.env.HOME + '/now', 'utf8')) }
        constructor(...args) { super(...(args.length ? args : [Date.now()])) }
      }
    `)
    writeFileSync(join(dir, 'now'), String(startTime))
    env.NODE_OPTIONS = '--require "' + setup + '"'
  }
  const child = spawn(process.execPath, [fileURLToPath(entry), ...args], { env })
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
    dir,
    child,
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
      devin: { status: 'ok', daily: { usedPercent: '45' } },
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

test('M1: show a non-ok account even without any windows', async t => {
  const server = start(t, { schemaVersion: 1, accounts: [
    { alias: 'work', active: true, usageStatus: 'token_expired', usage: null },
    { alias: 'empty', usageStatus: 'ok', usage: {} },
  ] })
  server.send(1)
  const { services } = (await server.receive()).result
  assert.deepEqual(services, [{
    name: 'Claude Code', agent: 'claude',
    rows: [{ label: 'work', active: true, status: 'token_expired', windows: [] }],
  }])
})

test('M3: cap overages and discard negative and nonnumeric values', async t => {
  const server = start(t, { schemaVersion: 1, accounts: [
    { alias: 'full', usage: { fiveHour: { pct: 100.4 }, sevenDay: { pct: -1 } } },
  ], otherAgents: { codex: { status: 'ok', primary: { usedPercent: 101 }, secondary: { usedPercent: '50' } } } })
  server.send(1)
  const { services } = (await server.receive()).result
  assert.deepEqual(services.map(s => s.rows[0].windows.map(w => w.usedPercent)), [[100], [100]])
})

const shortLimits = ['--test-limits', '250', '2500']

test('M2: the first reply times out, the late result supplies the next read', { timeout: 5000 }, async t => {
  const server = start(t, { schemaVersion: 1, accounts: [{ alias: 'team', usage: { sevenDay } }] },
    '/bin/sleep 1; /bin/cat "$HOME/result"', shortLimits)
  server.send(1)
  assert.ok((await server.receive()).error?.message)
  server.send(2)
  assert.ok((await server.receive()).error?.message)
  let late
  for (let id = 3; !late?.result && id < 150; id++) {
    await delay(20)
    server.send(id)
    late = await server.receive()
  }
  assert.equal(late.result?.services[0].rows[0].label, 'team')
  assert.equal(server.calls(), 'list --json\n')
})

function alive(pid) {
  try {
    process.kill(pid, 0)
    return true
  } catch (error) {
    if (error.code === 'ESRCH') return false
    throw error
  }
}

// On a busy Mac the fake can take seconds to start. Only the limit tests may stop it before a signal does.
const limitsFor = end => ['--test-limits', '250', end === 'limit' ? '4000' : '45000']

for (const end of ['limit', 'stdin', 'SIGTERM', 'SIGKILL']) {
  test(`M2: ${end} cleans up a grandchild in a new session and spares unrelated processes`, { timeout: 15000 }, async t => {
    const server = start(t, {}, 'exec "$NODE" "$HOME/fake.mjs" parent', limitsFor(end))
    const fake = join(server.dir, 'fake.mjs')
    const ids = join(server.dir, 'pids')
    writeFileSync(fake, `
      import { spawn } from 'node:child_process'
      import { existsSync, renameSync, writeFileSync } from 'node:fs'
      if (process.argv[2] === 'parent') {
        const grandchild = spawn(process.execPath, [process.argv[1], 'grandchild'], { detached: true, stdio: 'ignore' })
        writeFileSync(process.env.HOME + '/pids.new', JSON.stringify([process.pid, grandchild.pid]))
        renameSync(process.env.HOME + '/pids.new', process.env.HOME + '/pids')
      }
      const deadline = Date.now() + 10000
      setInterval(() => {
        if (!existsSync(process.argv[1]) || Date.now() > deadline) process.exit(0)
      }, 40)
    `)
    const unrelated = spawn(process.execPath, [fake, 'unrelated'], { detached: true, stdio: 'ignore', env: {} })
    const unrelatedClosed = once(unrelated, 'close')
    t.after(async () => {
      if (unrelated.exitCode === null) unrelated.kill()
      await unrelatedClosed
    })
    server.send(1)
    while (!existsSync(ids)) await delay(20, undefined, { signal: t.signal })
    const [parent, grandchild] = JSON.parse(readFileSync(ids, 'utf8'))
    assert.ok(alive(parent) && alive(grandchild))
    if (end === 'stdin') await server.close()
    else if (end !== 'limit') server.child.kill(end)
    const deadline = Date.now() + (end === 'limit' ? 6000 : 1600)
    while (Date.now() < deadline && (alive(parent) || alive(grandchild))) await delay(30)
    assert.equal(alive(parent), false, 'aswap still running')
    assert.equal(alive(grandchild), false, 'detached grandchild still running')
    assert.equal(alive(unrelated.pid), true)
  })
}

for (const end of ['limit', 'stdin', 'SIGTERM']) {
  test(`${end} lets aswap save a renewed login before it stops`, { timeout: 15000 }, async t => {
    const server = start(t, {}, 'exec "$NODE" "$HOME/fake.mjs"', limitsFor(end))
    writeFileSync(join(server.dir, 'fake.mjs'), `
      import { writeFileSync } from 'node:fs'
      process.on('SIGINT', () => setTimeout(() => {
        writeFileSync(process.env.HOME + '/saved', '')
        process.exit(130)
      }, 300))
      setTimeout(() => {}, 10000)
      writeFileSync(process.env.HOME + '/renewing', '')
    `)
    server.send(1)
    while (!existsSync(join(server.dir, 'renewing'))) await delay(20, undefined, { signal: t.signal })
    if (end === 'stdin') await server.close()
    else if (end === 'SIGTERM') server.child.kill(end)
    const deadline = Date.now() + 6000
    while (Date.now() < deadline && !existsSync(join(server.dir, 'saved'))) await delay(30)
    assert.ok(existsSync(join(server.dir, 'saved')), 'aswap was killed before it saved the login')
  })
}

for (const [name, startup] of [
  ['text printed by', 'echo Welcome; echo Careful >&2'],
  ['a background process left by', '/bin/sleep 20 & echo $! > "$HOME/background"'],
]) {
  test(`${name} a shell startup file does not hide the usage`, { timeout: 5000 }, async t => {
    const server = start(t, snapshot)
    writeFileSync(join(server.dir, 'login'), `#!/bin/sh\n${startup}\nexec /bin/sh -c "$3"`)
    server.send(1)
    const reply = await server.receive()
    const background = join(server.dir, 'background')
    if (existsSync(background)) process.kill(Number(readFileSync(background, 'utf8')))
    assert.equal(reply.result?.services[0].rows[0].label, 'team')
  })
}

const startTime = Date.parse('2035-01-01T00:00:00Z')
const minute = 60_000
const snapshot = { schemaVersion: 1, accounts: [{ alias: 'team', usage: { sevenDay } }] }

function setClock(server, elapsed) {
  writeFileSync(join(server.dir, 'now'), String(startTime + elapsed))
}

test('M2 cache: five-minute reads of a consistently slow command keep the previous readAt', { timeout: 15000 }, async t => {
  const server = start(t, snapshot, '/bin/sleep 1; /bin/cat "$HOME/result"', shortLimits, true)
  const observed = []
  for (let i = 0; i < 3; i++) {
    setClock(server, i * 5 * minute)
    server.send(i + 1)
    const reply = await server.receive()
    observed.push(reply.error ? 'error' : reply.result.readAt)
    await delay(2500)
  }
  assert.equal(server.calls(), 'list --json\n'.repeat(3))
  assert.deepEqual(observed, ['error', new Date(startTime).toISOString(), new Date(startTime + 5 * minute).toISOString()])
  setClock(server, 40 * minute + 1)
  server.send(4)
  assert.ok((await server.receive()).error?.message)
})

test('M2 cache: failure reuses the last success for at most 30 minutes, even within the failure cache', { timeout: 10000 }, async t => {
  const server = start(t, snapshot, '/bin/cat "$HOME/result"', ['--test-limits', '2000', '2500'], true)
  server.send(1)
  const first = await server.receive()
  assert.equal(first.result.readAt, new Date(startTime).toISOString())
  writeFileSync(join(server.dir, 'result'), 'invalid')
  setClock(server, 30 * minute - 30_000)
  server.send(2)
  assert.deepEqual(await server.receive(), { id: 2, result: first.result })
  setClock(server, 30 * minute - 1)
  server.send(3)
  assert.deepEqual(await server.receive(), { id: 3, result: first.result })
  setClock(server, 30 * minute + 1)
  server.send(4)
  assert.ok((await server.receive()).error?.message)
  assert.equal(server.calls(), 'list --json\n'.repeat(2))
})
