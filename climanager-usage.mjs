import { execFile } from 'node:child_process'
import { createInterface } from 'node:readline'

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
  if (!Number.isFinite(usedPercent) || usedPercent < 0 || usedPercent > 100) return null
  return { label, usedPercent, resetsAt: iso(value?.resetsAt) }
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
    const rows = candidates.filter(row => row.windows.length)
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

let child
let cached
let expiresAt = 0
let closing = false

function readUsage() {
  if (child || Date.now() < expiresAt) return cached
  cached = new Promise(resolve => {
    child = execFile(process.env.SHELL || '/bin/zsh', ['-l', '-c', 'exec aswap list --json'], {
      timeout: 12_000, killSignal: 'SIGKILL', maxBuffer: 1024 * 1024,
    }, (error, stdout) => {
      child = undefined
      expiresAt = Date.now() + 60_000
      try {
        if (!error) return resolve({ result: parseList(stdout) })
      } catch {}
      resolve({ error: { message: 'Could not read agent-swap usage.' } })
    })
    child.stdin?.end()
  })
  return cached
}

const input = createInterface({ input: process.stdin })
input.on('line', async line => {
  let request
  try {
    request = JSON.parse(line)
  } catch {
    return
  }
  if (!Number.isSafeInteger(request?.id)) return
  const reply = request.method === 'usage.read' ? await readUsage() : { error: { message: 'Unknown method.' } }
  if (!closing) process.stdout.write(JSON.stringify({ id: request.id, ...reply }) + '\n')
})

function stop() {
  closing = true
  child?.stdout?.destroy()
  child?.stderr?.destroy()
  child?.kill('SIGKILL')
  process.stdin.destroy()
}

input.on('close', stop)
process.on('SIGTERM', stop)
