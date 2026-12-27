import { execFileSync, fork, spawn } from 'node:child_process'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'

function labelOf(value) {
  if (typeof value !== 'string') return undefined
  const label = value.trim().replace(/\s+/g, ' ')
  if (!label.includes('@')) return label || undefined
  const match = /^([^@\s]+)@([^@\s]+)$/.exec(label)
  if (!match) return undefined
  const [, local, domain] = match
  return `${local.length > 2 ? local.slice(0, 2) : ''}…@${domain}`
}

function iso(value) {
  const ms = typeof value === 'string' ? Date.parse(value) : Number.isFinite(value) ? value * 1000 : NaN
  const date = new Date(ms)
  return Number.isFinite(date.getTime()) ? date.toISOString() : null
}

function usageWindow(label, value, usedPercent = value?.usedPercent) {
  if (usedPercent == null && Number.isFinite(value?.remainingPercent)) usedPercent = 100 - value.remainingPercent
  if (!Number.isFinite(usedPercent) || usedPercent < 0) return null
  return { label, usedPercent: Math.min(100, usedPercent), resetsAt: iso(value?.resetsAt) }
}

function claudeRow(account) {
  const usage = account?.usage ?? account?.lastGoodUsage
  const week = usage?.sevenDay
  const row = {
    label: labelOf(account?.alias) ?? labelOf(account?.email),
    active: account?.active === true,
    status: labelOf(account?.usageStatus),
    windows: [
      usageWindow('5h', usage?.fiveHour, usage?.fiveHour?.pct),
      usageWindow('7d', week, week?.pct),
    ].filter(Boolean),
  }
  const eta = iso(week?.projectedExhaustionAt)
  if (eta && week.willLastToReset === false && row.windows.some(w => w.label === '7d')) row.runsOutAt = eta
  return row
}

function codexWindow(value, fallback) {
  const minutes = value?.windowMinutes
  let label = fallback
  if (Number.isSafeInteger(minutes) && minutes > 0) {
    if (minutes % 1440 === 0) label = `${minutes / 1440}d`
    else if (minutes % 60 === 0) label = `${minutes / 60}h`
    else label = `${minutes}m`
  }
  return usageWindow(label, value)
}

function museWindow(allowance) {
  if (!allowance) return null
  const { used, limit } = allowance
  const percent = Number.isFinite(used) && Number.isFinite(limit) && limit > 0 ? used / limit * 100 : undefined
  return usageWindow('Plan', allowance, allowance.usedPercent ?? percent)
}

function parseList(stdout) {
  const data = JSON.parse(stdout)
  if (data?.schemaVersion !== 1 || 'error' in data || !Array.isArray(data.accounts)) throw new Error('Invalid list')
  const services = []
  function add(name, candidates, agent) {
    const rows = candidates.filter(row => row.windows.length || (row.status && row.status !== 'ok'))
    if (rows.length) services.push({ name, agent, rows })
  }
  add('Claude Code', data.accounts.map(claudeRow), 'claude')
  const { codex, devin, antigravity, muse, byteplus } = data.otherAgents ?? {}
  if (codex?.status === 'ok') {
    add('Codex', [{ windows: [
      codexWindow(codex.primary, '5h'), codexWindow(codex.secondary, '7d'),
    ].filter(Boolean) }], 'codex')
  }
  if (devin?.status === 'ok') {
    add('Devin', [{ windows: [
      usageWindow('1d', devin.daily), usageWindow('7d', devin.weekly),
    ].filter(Boolean) }])
  }
  const groups = antigravity?.quota?.groups
  if (antigravity?.status === 'ok' && Array.isArray(groups)) {
    add('Antigravity', groups.map(group => ({
      label: labelOf(group?.label) ?? labelOf(group?.id),
      windows: [usageWindow('5h', group?.fiveHour), usageWindow('7d', group?.weekly)].filter(Boolean),
    })))
  }
  if (muse?.status === 'ok') {
    add('Muse', [{ windows: [museWindow(muse.allowance)].filter(Boolean) }])
  }
  if (byteplus?.status === 'ok') {
    add('BytePlus', [{ windows: [
      usageWindow('5h', byteplus.primary), usageWindow('7d', byteplus.secondary), usageWindow('1mo', byteplus.monthly),
    ].filter(Boolean) }])
  }
  return { readAt: new Date().toISOString(), services }
}

const FAILURE = { error: { message: 'Could not read agent-swap usage.' } }

function processTable() {
  const table = new Map()
  const output = execFileSync('/bin/ps', ['-axo', 'pid=,ppid=,lstart='], {
    encoding: 'utf8', timeout: 600, maxBuffer: 4 * 1024 * 1024,
    stdio: ['ignore', 'pipe', 'ignore'], env: { LC_ALL: 'C' },
  })
  for (const line of output.split('\n')) {
    const match = line.trim().match(/^(\d+)\s+(\d+)\s+(.+)$/)
    if (match) table.set(Number(match[1]), { ppid: Number(match[2]), start: match[3] })
  }
  return table
}

// Start times by PID for the child and its descendants, seen unchanged in two readings.
function verifiedTree(child) {
  const verified = new Map()
  try {
    const original = processTable()
    const current = processTable()
    function collect(pid, parent) {
      const before = original.get(pid)
      const after = current.get(pid)
      if (before?.ppid !== parent || after?.ppid !== parent || before.start !== after.start) return
      for (const [id, row] of original) if (row.ppid === pid) collect(id, pid)
      verified.set(pid, before.start)
    }
    collect(child.pid, process.pid)
  } catch {}
  return verified
}

// aswap may hold a renewed login that is not saved yet, and the old one is already spent.
// SIGINT lets it finish the save (its token request has a 10-second timeout).
const SAVE_GRACE_MS = 12_000

function stopTree(child) {
  if (!child.pid || child.exitCode !== null || child.signalCode !== null) return
  const tree = verifiedTree(child)
  function killRest() {
    clearTimeout(timer)
    child.off('exit', killRest)
    const running = child.exitCode === null && child.signalCode === null
    const rest = running ? new Map([...tree, ...verifiedTree(child)]) : tree
    try {
      const current = processTable()
      for (const [pid, start] of rest) {
        if (current.get(pid)?.start !== start) continue
        try { process.kill(pid, 'SIGKILL') } catch {}
      }
    } catch {}
    child.kill('SIGKILL')
  }
  const timer = setTimeout(killRest, SAVE_GRACE_MS)
  child.once('exit', killRest)
  child.kill('SIGINT')
}

function collectUsage(limitMs) {
  // The list has its own pipe, because shell startup files may print to stdout.
  const child = spawn(process.env.SHELL || '/bin/zsh', ['-l', '-c', 'exec aswap list --json >&3 3>&-'], {
    stdio: ['ignore', 'ignore', 'ignore', 'pipe'],
  })
  const list = child.stdio[3]
  let stopped = false
  let output = ''
  let reply = FAILURE
  function stop() {
    if (stopped) return
    stopped = true
    stopTree(child)
    list.destroy()
  }
  // A background process from a startup file can keep the pipe open after aswap exits.
  function finishRead() {
    if (stopped) return
    try { reply = { result: parseList(output) } } catch { return }
    list.destroy()
  }
  const timer = setTimeout(stop, limitMs)
  process.once('disconnect', stop)
  process.once('SIGTERM', stop)
  child.on('error', stop)
  child.on('exit', code => {
    if (code === 0) finishRead()
    else list.destroy()
  })
  list.setEncoding('utf8').on('data', chunk => {
    output += chunk
    if (output.length > 1024 * 1024) stop()
    else if (child.exitCode === 0) finishRead()
  })
  child.on('close', () => {
    clearTimeout(timer)
    process.off('disconnect', stop)
    if (!process.connected) return
    process.send(reply, () => {
      if (process.connected) process.disconnect()
    })
  })
}

function serve(replyMs, limitMs) {
  let worker
  let pending
  let lastSuccess
  let reuseUntil = 0
  let nextRead = 0
  let closing = false

  function startRead() {
    worker = fork(fileURLToPath(import.meta.url), ['--collect', String(limitMs)], { silent: true, execArgv: [] })
    pending = new Promise(resolve => {
      const deadline = setTimeout(resolve, replyMs).unref()
      let reply
      worker.once('message', value => { reply = value })
      worker.once('error', () => resolve())
      worker.once('close', code => {
        clearTimeout(deadline)
        worker = undefined
        const finishedAt = Date.now()
        nextRead = finishedAt + 60_000
        if (code === 0 && reply?.result) {
          lastSuccess = reply
          reuseUntil = finishedAt + 30 * 60_000
        }
        resolve()
      })
    })
  }

  async function readUsage() {
    if (!worker && Date.now() >= nextRead) startRead()
    if (worker) await pending
    if (lastSuccess && Date.now() <= reuseUntil) return lastSuccess
    lastSuccess = undefined
    return FAILURE
  }

  const input = createInterface({ input: process.stdin })
  input.on('line', async line => {
    let request
    try {
      request = JSON.parse(line)
    } catch {
      return
    }
    if (closing || !Number.isSafeInteger(request?.id)) return
    const reply = request.method === 'usage.read' ? await readUsage() : { error: { message: 'Unknown method.' } }
    if (!closing) process.stdout.write(JSON.stringify({ id: request.id, ...reply }) + '\n')
  })

  function stop() {
    closing = true
    if (worker?.connected) worker.disconnect()
    process.stdin.destroy()
  }

  input.on('close', stop)
  process.on('SIGTERM', stop)
}

if (process.argv[2] === '--collect' && process.send) collectUsage(Number(process.argv[3]))
else if (process.argv[2] === '--test-limits') serve(Number(process.argv[3]), Number(process.argv[4]))
else serve(12_000, 45_000)
