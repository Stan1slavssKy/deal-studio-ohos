'use strict'
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require(process.env.VERA_TYPESCRIPT_PATH || 'typescript')
const {loadVera, sourceRoot} = require('./source-loader')
const disk = new Map(), handles = new Map(), operations = []
let nextFd = 1, failIo = false, failRename = false, writeLimit = Infinity, writeBudget = Infinity, failTruncate = false
function check() { if (failIo) throw Error('fixture IO failure') }
const fileIo = {
  OpenMode: {CREATE: 1, WRITE_ONLY: 2, TRUNC: 4, APPEND: 8},
  mkdirSync() { check() },
  statSync(p) {
    check()
    if (typeof p === 'number') return {size: handles.get(p).bytes.length}
    if (!disk.has(p)) throw Error('missing')
    return {size: Buffer.byteLength(disk.get(p))}
  },
  readTextSync(p) { check(); if (!disk.has(p)) throw Error('missing'); return disk.get(p) },
  openSync(p, flags) {
    check(); const fd = nextFd++
    if (flags & 4 || !disk.has(p)) disk.set(p, '')
    handles.set(fd, {path: p, bytes: Buffer.from(disk.get(p))})
    return {fd}
  },
  writeSync(fd, text) {
    check()
    const handle = handles.get(fd), bytes = Buffer.from(text)
    const written = Math.min(bytes.length, writeLimit, writeBudget)
    handle.bytes = Buffer.concat([handle.bytes, bytes.subarray(0, written)])
    disk.set(handle.path, handle.bytes.toString())
    writeBudget -= written
    operations.push(['write', handle.path])
    return written
  },
  truncateSync(fd, size) {
    check(); if (failTruncate) throw Error('truncate unavailable')
    const handle = handles.get(fd)
    handle.bytes = handle.bytes.subarray(0, size)
    disk.set(handle.path, handle.bytes.toString())
  },
  closeSync(file) { handles.delete(file.fd) },
  renameSync(from, to) {
    check(); if (failRename) throw Error('rename unavailable')
    assert(disk.has(from)); disk.set(to, disk.get(from)); disk.delete(from); operations.push(['rename', from, to])
  }
}
let nativeGenerate = () => { throw Error('unconfigured native fixture') }
let decoderFlushes = 0
globalThis.__veraModules = {
  '@kit.CoreFileKit': {fileIo},
  '@kit.ArkTS': {util: {
    TextEncoder: class { encodeInto(text) { return new TextEncoder().encode(text) } },
    TextDecoder: {create(encoding) {
      const decoder = new TextDecoder(encoding)
      return {decodeToString(bytes, options) {
        if (options?.stream === false) decoderFlushes++
        return decoder.decode(bytes, options)
      }}
    }}
  }},
  'libllama.so': {default: {llamaInit: () => true, llamaGenerate: (...args) => nativeGenerate(...args), llamaStop() {}, llamaFree() {}}}
}
const {GenerationMonitor, GenerationEnd, generationMonitor, redactGenerationText} = loadVera('GenerationMonitor')
const {SettingsStore, settings} = loadVera('SettingsStore')
const {DeepSeekEngine} = loadVera('DeepSeekEngine')
const {LlamaEngine, LlamaConfig, GenerateRequest} = loadVera('LlamaEngine')
const {OperationController} = loadVera('OperationCancellation')
const root = '/fixture/vera'
const logPath = stem => root + '/' + stem + '-live.jsonl'
const events = stem => (disk.get(logPath(stem)) || '').trim().split('\n').filter(Boolean).map(line => JSON.parse(line))
const forId = (stem, id) => events(stem).filter(e => e.id === id)
const success = () => Object.assign(new GenerationEnd(), {finish: 'stop'})
function assertSequence(records) {
  assert.equal(records[0].event, 'begin')
  assert.equal(records.at(-1).event, 'end')
  assert.deepEqual(records.map(e => e.seq), records.map((_, index) => index))
}
function failStringify(predicate, operation) {
  const stringify = JSON.stringify
  try {
    JSON.stringify = function(value, ...args) {
      if (predicate(value)) throw Error('fixture serialization failure')
      return stringify(value, ...args)
    }
    return operation()
  } finally { JSON.stringify = stringify }
}
const wait = () => new Promise(resolve => setImmediate(resolve))
async function until(predicate) {
  const deadline = Date.now() + 1000
  while (!predicate()) { assert(Date.now() < deadline, 'request starts promptly'); await wait() }
}
function observed(promise) { return promise.then(value => ({value}), error => ({error})) }
function sse(delta, finish = null, usage) {
  return 'data: ' + JSON.stringify({choices: [{delta, finish_reason: finish}], ...(usage ? {usage} : {})}) + '\n\n'
}
const clients = []
globalThis.__veraHttp = () => {
  let emit, queued, resolve, reject
  const pending = new Promise((yes, no) => { resolve = yes; reject = no })
  const client = {
    destroyed: 0, detached: 0,
    on(_event, callback) { emit = queued = callback },
    off() { client.detached++; emit = null }, destroy() { client.destroyed++ },
    requestInStream(_url, options) { client.body = JSON.parse(options.extraData); return pending },
    emit(text, late = false) {
      const bytes = typeof text === 'string' ? Buffer.from(text) : text
      ;(late ? queued : emit)(bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength))
    },
    finish: (code = 200) => resolve(code), reject
  }
  clients.push(client)
  return client
}

async function monitorContract() {
  const monitor = new GenerationMonitor()
  monitor.init('/fixture', 'deepseek')
  assert.deepEqual(JSON.parse(disk.get(root + '/generation-mode.json')), {version: 1, mode: 'deepseek'})
  assert(operations.some(op => op[0] === 'rename' && op[2] === root + '/generation-mode.json'))
  const realNow = Date.now
  try {
    Date.now = () => 1000
    const timed = monitor.begin('cloud', 'plan', 'model', '1', 'timed')
    Date.now = () => 1025
    timed.end(success())
    assert.equal(forId('cloud', timed.id).at(-1).elapsed_ms, 25)
  } finally { Date.now = realNow }
  const a = monitor.begin('cloud', 'plan', 'model', '1', 'system\nuser café', 12)
  assert.equal(disk.get(root + '/cloud-prompt.txt'), 'system\nuser café')
  assert.equal(events('cloud').at(-1).budget, 12)
  a.delta('reasoning', 'think')
  assert.equal(forId('cloud', a.id).length, 1)
  await new Promise(resolve => setTimeout(resolve, 130))
  assert.equal(forId('cloud', a.id).at(-1).channel, 'reasoning')
  a.delta('tool', 'x'.repeat(4096))
  assert.equal(forId('cloud', a.id).at(-1).channel, 'tool')
  a.delta('content', 'é'.repeat(2048))
  assert.equal(forId('cloud', a.id).at(-1).text, 'é'.repeat(2048), 'flush limit counts UTF-8 bytes')
  monitor.setMode('local')
  const b = monitor.begin('cloud', 'plan', 'model', '2', 'local planning')
  a.delta('content', 'old path'); b.delta('content', 'new path')
  b.end(success()); a.end(success()); a.fail('ignored'); a.delta('content', 'ignored')
  assert.equal(forId('cloud', a.id).filter(e => e.event === 'end').length, 1)
  assert.equal(forId('local', b.id)[0].source, 'cloud')
  assert.equal(forId('local', b.id).at(-1).input_tokens, undefined)
  assert.equal(forId('cloud', a.id).at(-2).text, 'old path')
  assert.notEqual(a.id, b.id)
  assert.match(a.id, /^\d+-[a-f\d]+-\d+$/)
  assert(Number.isFinite(Date.parse(forId('cloud', a.id)[0].time)))
  monitor.setMode('server')
  const c = monitor.begin('server', 'program rewrite', '', '3', 'server ask')
  c.cancel(); c.end(success())
  assert.equal(forId('server', c.id).at(-1).status, 'cancelled')
  assert.equal(disk.get(root + '/server-prompt.txt'), 'server ask')
  monitor.setMode('invalid')
  assert.equal(JSON.parse(disk.get(root + '/generation-mode.json')).mode, 'server')
  const secret = monitor.begin('server', 'request', '', '4', 'Authorization: Bearer fixture-auth\nsk-fixture_secret')
  secret.delta('content', 'Bearer fixture-auth sk-fixture_secret')
  secret.fail('Authorization: Bearer fixture-auth sk-fixture_secret')
  assert(!JSON.stringify(forId('server', secret.id)).includes('fixture-auth'))
  assert(!JSON.stringify(forId('server', secret.id)).includes('sk-fixture_secret'))
  assertSequence(forId('cloud', a.id))
  assertSequence(forId('local', b.id))
  assertSequence(forId('server', c.id))
  assertSequence(forId('server', secret.id))
  const hugePrompt = '\u0000'.repeat(300000) + '😀'
  const huge = monitor.begin('server', 'request', 'model', '8', hugePrompt)
  huge.delta('invalid', 'ignored'); huge.delta('content', '')
  huge.delta('content', '😀'.repeat(140000))
  huge.end(Object.assign(success(), {input_tokens: NaN, cached_tokens: Infinity, output_tokens: -1}))
  const hugeEvents = forId('server', huge.id)
  assertSequence(hugeEvents)
  assert.equal(hugeEvents[0].prompt.length, 262144)
  assert(hugeEvents[0].prompt.endsWith('\n[truncated]'))
  assert.equal(disk.get(root + '/server-prompt.txt'), hugePrompt, 'separate last prompt remains complete')
  assert(hugeEvents.every(e => Buffer.byteLength(JSON.stringify(e)) < 2 * 1024 * 1024))
  assert.equal(hugeEvents.filter(e => e.event === 'delta').map(e => e.text).join(''), '😀'.repeat(140000))
  assert.equal(hugeEvents.at(-1).input_tokens, undefined)
  assert.equal(hugeEvents.at(-1).cached_tokens, undefined)
  assert.equal(hugeEvents.at(-1).output_tokens, undefined)
  const opaque = 'opaque"key\\with\ncontrols'
  const exact = monitor.begin('server', 'request', 'model', '9', JSON.stringify([opaque]), undefined, opaque)
  exact.delta('content', opaque)
  exact.fail(opaque + 'x'.repeat(100000))
  assertSequence(forId('server', exact.id))
  assert(!JSON.stringify(forId('server', exact.id)).includes('opaque'))
  assert(!disk.get(root + '/server-prompt.txt').includes('opaque'))
  assert(forId('server', exact.id).at(-1).error.length <= 2048)
  disk.set(logPath('server'), ' '.repeat(4 * 1024 * 1024))
  const rotated = monitor.begin('server', 'request', '', '5', 'next')
  assert.equal(Buffer.byteLength(disk.get(logPath('server') + '.1')), 4 * 1024 * 1024)
  disk.set(logPath('server'), disk.get(logPath('server')) + ' '.repeat(4 * 1024 * 1024))
  const overlap = monitor.begin('server', 'request', '', '6', 'overlap')
  assert.equal(disk.get(logPath('server') + '.1').trim(), '', 'no rotation during active requests')
  rotated.end(success()); overlap.end(success())
  const again = monitor.begin('server', 'request', '', '7', 'again')
  assert(disk.get(logPath('server') + '.1').includes(rotated.id))
  again.end(success())
  const marker = disk.get(root + '/generation-mode.json')
  failRename = true
  monitor.setMode('local')
  assert.equal(disk.get(root + '/generation-mode.json'), marker, 'failed rename leaves old complete descriptor')
  failRename = false
  failIo = true
  assert.doesNotThrow(() => {
    monitor.init('/unwritable', 'deepseek')
    const failed = monitor.begin('cloud', 'plan', 'model', '1', 'prompt')
    failed.delta('content', 'x'.repeat(4096)); failed.fail('failure'); failed.cancel()
  })
  failIo = false
  assert.equal(handles.size, 0)
  const short = new GenerationMonitor()
  short.init('/short', 'deepseek')
  writeLimit = 1
  const shortLog = short.begin('cloud', 'plan', 'model', '1', 'café 😀')
  shortLog.delta('content', 'é😀'); shortLog.end(success())
  writeLimit = Infinity
  const shortPath = '/short/vera/cloud-live.jsonl'
  const shortEvents = disk.get(shortPath).trim().split('\n').map(line => JSON.parse(line))
  assertSequence(shortEvents)
  assert.equal(shortEvents[1].text, 'é😀', 'short writes preserve split UTF-8 bytes')
  const preserved = disk.get('/short/vera/generation-mode.json')
  writeBudget = 7
  short.setMode('local')
  writeBudget = Infinity
  assert.equal(disk.get('/short/vera/generation-mode.json'), preserved)
  short.setMode('deepseek')
  const interrupted = short.begin('cloud', 'plan', 'model', '2', 'partial')
  const beforePartial = disk.get(shortPath)
  writeBudget = 13
  interrupted.delta('content', 'x'.repeat(4096))
  writeBudget = Infinity
  interrupted.end(success())
  short.begin('cloud', 'plan', 'model', '3', 'no more writes').cancel()
  assert.equal(disk.get(shortPath), beforePartial, 'partial append is rolled back and failed path disabled')
  const corrupt = new GenerationMonitor(); corrupt.init('/corrupt', 'deepseek')
  const corruptLog = corrupt.begin('cloud', 'plan', 'model', '1', 'partial')
  failTruncate = true; writeBudget = 13
  corruptLog.delta('content', 'x'.repeat(4096))
  const partial = disk.get('/corrupt/vera/cloud-live.jsonl')
  failTruncate = false; writeBudget = Infinity
  corruptLog.cancel()
  corrupt.begin('cloud', 'plan', 'model', '2', 'blocked').cancel()
  assert.equal(disk.get('/corrupt/vera/cloud-live.jsonl'), partial, 'never append after an unrepairable partial tail')
  const serial = new GenerationMonitor(); serial.init('/serialize', 'deepseek')
  assert.doesNotThrow(() => failStringify(() => true, () => {
    serial.init('/serialize', 'local'); serial.setMode('deepseek')
    const log = serial.begin('cloud', 'plan', 'model', '1', 'prompt')
    log.delta('content', 'delta'); log.end(success()); log.cancel()
  }))
  assert.equal(serial.active.size, 0, 'serialization failure still releases request ownership')
  const badEnd = serial.begin('cloud', 'plan', 'model', '3', 'end failure')
  failStringify(value => value?.event === 'end', () => badEnd.end(success()))
  assert.equal(serial.active.size, 0, 'failed end serialization releases ownership')
  const afterEndFailure = disk.get('/serialize/vera/cloud-live.jsonl')
  badEnd.cancel(); badEnd.delta('content', 'ignored')
  assert.equal(disk.get('/serialize/vera/cloud-live.jsonl'), afterEndFailure, 'failed end stays terminal')
  const recovered = serial.begin('cloud', 'plan', 'model', '2', 'recovered')
  failStringify(e => e?.event === 'delta', () => recovered.delta('content', 'lost'))
  recovered.delta('content', 'kept'); recovered.end(success())
  const recoveredEvents = disk.get('/serialize/vera/cloud-live.jsonl').trim().split('\n').map(line => JSON.parse(line)).filter(e => e.id === recovered.id)
  assertSequence(recoveredEvents)
  assert.equal(recoveredEvents[1].text, 'kept')
  assert.equal(handles.size, 0)
}

async function streamRedactionContract() {
  const monitor = new GenerationMonitor()
  monitor.init('/stream', 'deepseek')
  const streamPath = '/stream/vera/cloud-live.jsonl'
  const records = log => (disk.get(streamPath) || '').trim().split('\n').filter(Boolean).map(line => JSON.parse(line)).filter(e => e.id === log.id)
  const output = (log, channel = 'content') => records(log).filter(e => e.event === 'delta' && e.channel === channel).map(e => e.text).join('')
  const begin = key => monitor.begin('cloud', 'plan', 'model', '1', '', undefined, key)
  const terminal = (log, method) => method === 'end' ? log.end(success()) : method === 'fail' ? log.fail('fixture failure') : log.cancel()
  const key = 'opaque-fixture-credential_42'
  const cases = [
    [key, key, '[redacted]'],
    ['opaque"key\\with\ncontrols', 'opaque"key\\with\ncontrols', '[redacted]'],
    ['opaque"key\\with\ncontrols', JSON.stringify('opaque"key\\with\ncontrols').slice(1, -1), '[redacted]'],
    ['', 'sk-fixture_secret-42', '[redacted]'],
    ['', 'Bearer fixture-secret', '[redacted]'],
    ['', 'bAsIc fixture-secret', '[redacted]'],
    ['', 'Authorization: fixture-secret', '[redacted]'],
    ['', 'AUTHORIZATION = Bearer fixture-secret', '[redacted]'],
    ['', '"authorization": "Bearer fixture-secret"', '"[redacted]"'],
    ['', "authorization='fixture-secret'", "[redacted]'"]
  ]
  for (const [credential, text, expected] of cases) {
    for (let boundary = 1; boundary < text.length; boundary++) {
      for (const method of ['end', 'fail', 'cancel']) {
        const log = begin(credential)
        log.delta('content', text.slice(0, boundary)); log.flush()
        assert(!output(log).includes('fixture-secret'))
        log.delta('content', text.slice(boundary)); log.flush()
        terminal(log, method)
        const safe = output(log)
        assert.equal(safe, expected, `${text} split ${boundary}`)
        assert(!safe.includes(credential || 'fixture-secret'), `${text} split ${boundary}: ${safe}`)
        assert(!safe.includes('fixture_secret'))
        assertSequence(records(log))
      }
    }
  }
  const normal = 'record State { value: Int }\nfn view() { let basic = "basket"; let author = "authoritative"; let snake = "skate"; let x = "café 😀"; return ui.Text(x) }\n'
  for (let boundary = 1; boundary < normal.length; boundary++) {
    const log = begin(key)
    log.delta('content', normal.slice(0, boundary)); log.flush()
    log.delta('content', normal.slice(boundary)); log.end(success())
    assert.equal(output(log), normal, `source fidelity at split ${boundary}`)
    assertSequence(records(log))
  }
  const characterwise = begin(key)
  for (const ch of normal) { characterwise.delta('content', ch); characterwise.flush() }
  characterwise.end(success())
  assert.equal(output(characterwise), normal)
  for (const text of ['Bearer fixture-secret', 'Authorization: fixture-secret', 'sk-fixture_secret-42']) {
    const log = begin(key)
    for (const ch of text) { log.delta('content', ch); log.flush() }
    log.end(success())
    assert.equal(output(log), '[redacted]', 'one-character chunks preserve generic redaction state')
  }
  for (const method of ['end', 'fail', 'cancel']) {
    const log = begin(key)
    log.delta('content', 'Authorization: fixture-secret')
    terminal(log, method)
    const complete = disk.get(streamPath)
    await new Promise(resolve => setTimeout(resolve, 130))
    assert.equal(disk.get(streamPath), complete, 'terminal redaction cancels pending timer')
  }
  const channels = begin(key)
  channels.delta('content', key.slice(0, 10))
  channels.delta('reasoning', 'unrelated reasoning')
  channels.delta('tool', 'sk-')
  channels.flush()
  assert.equal(output(channels, 'content'), '')
  channels.delta('content', key.slice(10))
  channels.delta('tool', 'tool-secret ')
  channels.delta('reasoning', ' more')
  channels.cancel()
  assert.equal(output(channels), '[redacted]')
  assert.equal(output(channels, 'reasoning'), 'unrelated reasoning more')
  assert.equal(output(channels, 'tool'), '[redacted] ')
  const other = begin(key)
  other.delta('content', 'Bearer ')
  const independent = begin(key)
  independent.delta('content', 'ordinary code'); independent.end(success())
  other.delta('content', 'hidden'); other.cancel()
  assert.equal(output(independent), 'ordinary code')
  assert.equal(output(other), '[redacted]')
  for (const text of [key, 'sk-fixture-secret', 'Bearer fixture-secret', 'Authorization: fixture-secret']) {
    const log = begin(key)
    for (const ch of text) {
      log.delta('content', ch)
      await new Promise(resolve => setTimeout(resolve, 110))
      assert(!output(log).includes('fixture-secret'))
      assert(!output(log).includes(key))
    }
    log.cancel()
    assert.equal(output(log), '[redacted]')
    assertSequence(records(log))
  }
  const timed = begin(key)
  timed.delta('content', 'ordinary identifier')
  await new Promise(resolve => setTimeout(resolve, 130))
  assert.equal(output(timed), 'ordinary identifier', 'normal words do not wait for delimiters')
  timed.cancel()
  for (let boundary = 1; boundary < key.length; boundary++) {
    const log = begin(key)
    log.delta('content', key.slice(0, boundary)); log.flush(); log.cancel()
    assert.equal(output(log), '[redacted]', 'cancellation masks incomplete known credentials')
  }
  for (const marker of ['sk-', 'Bearer ', 'Authorization:', 'Bearer' + ' '.repeat(200), 'Authorization' + ' '.repeat(200)]) {
    const log = begin(key)
    log.delta('content', marker)
    for (let i = 0; i < 100; i++) {
      log.delta('content', 'x'.repeat(4096)); log.flush()
      const state = log.redactors.get('content')
      assert(state.pending.length <= 128)
      assert(state.exactPending.length < key.length)
    }
    log.delta('content', '\nordinary output'); log.cancel()
    assert.equal(output(log), '[redacted]\nordinary output')
    assert.equal(log.redactors.size, 0, 'terminal clears credential state')
  }
}

async function engineContract() {
  disk.clear()
  const store = new SettingsStore()
  store.init('/fixture')
  assert.equal(JSON.parse(disk.get(root + '/generation-mode.json')).mode, 'deepseek')
  store.setMode('server')
  const restart = new SettingsStore(); restart.init('/fixture')
  assert.equal(JSON.parse(disk.get(root + '/generation-mode.json')).mode, 'server')
  settings.init('/fixture'); settings.setMode('local'); settings.setApiKey('fixture-opaque-credential')
  const engine = new DeepSeekEngine(), owner = new OperationController()
  const a = observed(engine.extractSketch('system', 'plan fixture-opaque-credential', () => {}, false, owner))
  await until(() => clients[0]?.body)
  const aId = events('local').at(-1).id
  settings.setMode('deepseek')
  const b = observed(engine.extractTemplateContent('system', 'section', 100, 'A section of its own'))
  await until(() => clients[1]?.body)
  const bId = events('cloud').at(-1).id
  const unicode = Buffer.from(sse({content: 'café'})), split = unicode.indexOf(0xc3) + 1
  clients[0].emit(unicode.subarray(0, split))
  clients[1].emit(sse({reasoning_content: 'reason', tool_calls: [{index: 0, function: {name: 'lookup', arguments: '{}'}}]}))
  clients[1].emit(sse({content: 'section'}, 'stop', {prompt_tokens: 8, completion_tokens: 3, prompt_tokens_details: {cached_tokens: 4}}))
  clients[1].finish(); assert.equal((await b).value, 'section')
  clients[0].emit(unicode.subarray(split))
  owner.cancel()
  assert.equal(forId('local', aId).at(-1).status, 'cancelled', 'cancel ends before transport settles')
  assert.equal((await a).error.name, 'OperationCancelledError')
  clients[0].emit(sse({content: 'late'}), true); clients[0].finish(); await wait()
  assert.deepEqual(forId('local', aId).map(e => e.event), ['begin', 'delta', 'end'])
  assert.equal(forId('local', aId)[1].text, 'café')
  assert.equal(forId('local', aId)[0].kind, 'plan')
  assert.deepEqual(forId('cloud', bId).filter(e => e.event === 'delta').map(e => e.channel), ['reasoning', 'tool', 'content'])
  assert.equal(forId('cloud', bId)[0].kind, 'section')
  assert.equal(forId('cloud', bId).at(-1).cached_tokens, 4)
  assert.equal(forId('cloud', bId).at(-1).input_tokens, 8)
  assert.equal(forId('cloud', bId).at(-1).output_tokens, 3)
  assert.equal(forId('cloud', bId).at(-1).finish, 'stop')
  assertSequence(forId('local', aId)); assertSequence(forId('cloud', bId))
  assert.equal(clients[1].destroyed, 1); assert.equal(clients[1].detached, 1)
  const replacedWorker = new DeepSeekEngine(), replacedIndex = clients.length
  const replaced = observed(replacedWorker.streamOnce([{role: 'user', content: 'old client'}], 0, 10, () => {}, 'off', 'plan', 1))
  const replacedId = events('cloud').at(-1).id
  const replacement = observed(replacedWorker.streamOnce([{role: 'user', content: 'new client'}], 0, 10, () => {}, 'off', 'plan', 2))
  clients[replacedIndex + 1].emit(sse({content: 'new'}, 'stop')); clients[replacedIndex + 1].finish(); await replacement
  replacedWorker.operationCancellation.cancel()
  assert.equal(forId('cloud', replacedId).at(-1).status, 'cancelled', 'replaced client retains its own cancellation log')
  clients[replacedIndex].finish(); await replaced
  assert.equal(forId('cloud', replacedId).filter(e => e.event === 'end').length, 1)
  for (const failure of ['network', 'http', 'create']) {
    const index = clients.length
    const factory = globalThis.__veraHttp
    if (failure === 'create') globalThis.__veraHttp = () => { throw Error('Authorization: Bearer fixture-opaque-credential') }
    const result = observed(engine.extractSketch('system', failure))
    if (failure !== 'create') {
      await until(() => clients[index]?.body)
      if (failure === 'network') clients[index].reject(Error('Authorization: Bearer fixture-opaque-credential'))
      else { clients[index].emit('Authorization: Bearer fixture-opaque-credential'); clients[index].finish(401) }
    }
    assert.equal((await result).value, null)
    globalThis.__veraHttp = factory
    const last = events('cloud').at(-1)
    assert.equal(last.status, 'error'); assert.equal(last.input_tokens, undefined)
    assert.equal(forId('cloud', last.id).filter(e => e.event === 'end').length, 1)
  }
  const request = Object.assign(new GenerateRequest(), {userPrompt: 'edit', repairByEdit: true, toolsOff: true})
  const index = clients.length, program = observed(engine.generate(request, () => {}))
  await until(() => clients[index]?.body)
  clients[index].emit(sse({content: 'edits'}, 'stop')); clients[index].finish(); await program
  assert.equal(events('cloud').findLast(e => e.event === 'begin').kind, 'program edit')
  assert.equal(events('cloud').at(-1).output_tokens, undefined)
  const tailIndex = clients.length
  const tail = observed(engine.extractSketch('system', 'tail'))
  await until(() => clients[tailIndex]?.body)
  const tailId = events('cloud').at(-1).id
  clients[tailIndex].emit(sse({content: 'tail café'}, 'length', {
    prompt_tokens: 0, completion_tokens: 0, prompt_cache_hit_tokens: 0
  }).trimEnd())
  clients[tailIndex].finish()
  assert.equal((await tail).value, 'tail café', 'EOF flushes an SSE line with no final newline')
  assertSequence(forId('cloud', tailId))
  assert.equal(forId('cloud', tailId).at(-1).finish, 'length')
  assert.equal(forId('cloud', tailId).at(-1).input_tokens, 0)
  assert.equal(forId('cloud', tailId).at(-1).cached_tokens, 0)
  assert.equal(forId('cloud', tailId).at(-1).output_tokens, 0)
  const flushIndex = clients.length
  const flush = observed(engine.extractSketch('system', 'decoder flush'))
  await until(() => clients[flushIndex]?.body)
  clients[flushIndex].emit(Buffer.concat([Buffer.from('data: {"choices":[{"delta":{"content":"'), Buffer.from([0xc3])]))
  const beforeFlush = decoderFlushes
  clients[flushIndex].finish()
  assert.equal((await flush).value, '')
  assert.equal(decoderFlushes, beforeFlush + 1, 'decoder state is flushed at successful EOF')
  assert.equal(events('cloud').at(-1).finish, 'unknown', 'missing finish reason is not synthesized as done')
  const errorIndex = clients.length
  const failedProgram = observed(engine.generate(new GenerateRequest(), () => {}))
  await until(() => clients[errorIndex]?.body)
  clients[errorIndex].emit(JSON.stringify({error: {message: 'fixture-opaque-credential ' + 'x'.repeat(100000)}}))
  clients[errorIndex].finish(500)
  const errorResult = await failedProgram
  assert(errorResult.error.message.length <= 2048)
  assert(!errorResult.error.message.includes('fixture-opaque-credential'))
  assert.equal(events('cloud').at(-1).error, 'HTTP 500')
  const secretIndex = clients.length
  const secretRun = observed(engine.extractSketch('system', 'stream secret fixture'))
  await until(() => clients[secretIndex]?.body)
  const secretId = events('cloud').at(-1).id
  clients[secretIndex].emit(sse({content: 'fixture-opaque-'}))
  await new Promise(resolve => setTimeout(resolve, 130))
  clients[secretIndex].emit(sse({reasoning_content: 'independent reasoning'}))
  clients[secretIndex].emit(sse({content: 'credential'}, 'stop'))
  clients[secretIndex].finish()
  assert.equal((await secretRun).value, 'fixture-opaque-credential', 'redaction must not alter delivered model text')
  assert.equal(forId('cloud', secretId).filter(e => e.channel === 'content').map(e => e.text).join(''), '[redacted]')
  assertSequence(forId('cloud', secretId))
  const serializeIndex = clients.length
  const stringify = JSON.stringify
  let serialize
  try {
    JSON.stringify = function(value, ...args) {
      if (Array.isArray(value) && value[0]?.role) throw Error('logging prompt failed')
      return stringify(value, ...args)
    }
    serialize = observed(engine.extractSketch('system', 'still generated'))
    await until(() => clients[serializeIndex]?.body)
  } finally { JSON.stringify = stringify }
  clients[serializeIndex].emit(sse({content: 'generated'}, 'stop')); clients[serializeIndex].finish()
  assert.equal((await serialize).value, 'generated', 'logging prompt serialization cannot prevent transport')
  const toolIndex = clients.length
  const tool = observed(engine.extractTemplateContent('system', 'tools', 100))
  await until(() => clients[toolIndex]?.body)
  const toolEvent = sse({content: 'okay', tool_calls: [{index: 0, function: {name: 'lookup', arguments: '{}'}}]}, 'stop')
  failStringify(value => Array.isArray(value) && value[0]?.function, () => clients[toolIndex].emit(toolEvent))
  clients[toolIndex].finish(); assert.equal((await tool).value, 'okay')
  const deltaIndex = clients.length
  const lostDelta = observed(engine.extractSketch('system', 'delta logging failed'))
  await until(() => clients[deltaIndex]?.body)
  const deltaEvent = sse({content: 'still delivered'}, 'stop')
  failStringify(value => value?.event === 'delta', () => clients[deltaIndex].emit(deltaEvent))
  clients[deltaIndex].finish(); assert.equal((await lostDelta).value, 'still delivered')
  assert(![...disk].filter(([p]) => /live\.jsonl|prompt\.txt/.test(p)).some(([, text]) => text.includes('fixture-opaque-credential')))
  settings.setMode('local')
  const local = new LlamaEngine(), config = Object.assign(new LlamaConfig(), {modelPath: '/models/fixture.gguf'})
  assert(local.init(config))
  nativeGenerate = (_params, token) => { token('local café'); return {text: 'local café', inputTokens: 5, outputTokens: 2} }
  assert.equal(local.generate(Object.assign(new GenerateRequest(), {userPrompt: 'fixture-opaque-credential'}), () => {}).text, 'local café')
  assert.equal(events('local').at(-1).output_tokens, 2)
  assert.equal(events('local').at(-1).finish, 'unknown', 'native API supplies no finish reason')
  assertSequence(forId('local', events('local').at(-1).id))
  nativeGenerate = () => ({text: 'limited', inputTokens: 1, outputTokens: 1, finishReason: 'length'})
  assert.equal(local.generate(new GenerateRequest(), () => {}).finishReason, 'length')
  assert.equal(events('local').at(-1).finish, 'length', 'preserve a genuine future native finish reason')
  nativeGenerate = () => ({text: 'empty reason', inputTokens: 1, outputTokens: 1, finishReason: ''})
  assert.equal(local.generate(new GenerateRequest(), () => {}).finishReason, 'unknown')
  nativeGenerate = (_params, token) => { token('before stop'); local.stop(); token('late'); return {text: '', inputTokens: 1, outputTokens: 0} }
  local.generate(new GenerateRequest(), () => {})
  const localEnd = events('local').at(-1)
  assert.equal(localEnd.status, 'cancelled')
  assert(!forId('local', localEnd.id).some(e => e.text === 'late'))
  nativeGenerate = () => { throw Error('Bearer fixture-secret') }
  local.generate(new GenerateRequest(), () => {})
  assert.equal(events('local').at(-1).status, 'error')
  assertSequence(forId('local', events('local').at(-1).id))
  assert(![...disk].filter(([p]) => /live\.jsonl|prompt\.txt/.test(p)).some(([, text]) => text.includes('fixture-opaque-credential')))
}

async function serverContract() {
  const source = fs.readFileSync(path.join(sourceRoot, 'pages/GeneratePage.ets'), 'utf8')
  const start = source.indexOf('  private async doServerGenerate(')
  const end = source.indexOf('\n  /**', start)
  const compiled = ts.transpileModule('class Page { ' + source.slice(start, end) + '\n}', {
    compilerOptions: {target: ts.ScriptTarget.ES2020}, reportDiagnostics: true
  })
  assert.equal(compiled.diagnostics.length, 0)
  let response, rejectResponse
  const transport = {destroy() {}, request() { return new Promise((yes, no) => { response = yes; rejectResponse = no }) }}
  class Data {}
  const Page = new Function('generationMonitor', 'GenerationEnd', 'redactGenerationText', 'http', 'serverUrl', 'AttemptMetrics', 'RunTotals', 'SourceDelta',
    'appRefinementNote', 'decodeServerResponse', 'TAB_PREVIEW', 'Curve', 'sourceScreenIds', compiled.outputText + '; return Page')(
    generationMonitor, GenerationEnd, redactGenerationText, {createHttp: () => transport, RequestMethod: {POST: 'POST'}}, () => 'fixture', Data, Data, Data,
    () => '', body => JSON.parse(body), 'preview', {EaseInOut: 0}, () => [])
  function page() {
    const operation = new OperationController()
    return Object.assign(new Page(), {prompt: 'server ask', runId: 0, previousSource: '', pendingHistory: 'server ask', makeWidget: false,
      prepareRequest() {}, beginOperation: () => operation, resetRunMetrics() {}, startRun() {}, beginMetricAttempt() {},
      countModelCall() {}, finishMetrics() {}, acceptRequest() {}, operation,
      getUIContext: () => ({animateTo: (_options, fn) => fn()})})
  }
  settings.setMode('server')
  const cancelled = page(), pending = cancelled.doServerGenerate()
  cancelled.operation.cancel()
  assert.equal(events('server').at(-1).status, 'cancelled')
  rejectResponse(Error('Bearer fixture-secret')); await pending
  const invalid = page(), invalidRun = invalid.doServerGenerate()
  response({responseCode: 200, result: JSON.stringify({source: 'partial', bytecode: ''})}); await invalidRun
  assert.equal(events('server').at(-1).status, 'error')
  const valid = page(), validRun = valid.doServerGenerate()
  response({responseCode: 200, result: JSON.stringify({source: 'program source', bytecode: 'bytecode'})}); await validRun
  assert.equal(events('server').at(-1).finish, 'stop')
  assert.equal(events('server').at(-2).text, 'program source')
  const failed = page(), failedRun = failed.doServerGenerate()
  response({responseCode: 500, result: JSON.stringify({diagnostics: [{message: 'bad', generatedSource: 'failed source'}]})}); await failedRun
  assert.equal(events('server').at(-1).status, 'error')
  assert.equal(events('server').at(-2).text, 'failed source')
  assert(!fs.readFileSync(path.join(sourceRoot, 'vera/GenerationMonitor.ets'), 'utf8').includes('LocalModel'))
}

;(async () => {
  await monitorContract(); await streamRedactionContract(); await engineContract(); await serverContract()
  assert.equal(handles.size, 0)
  console.log('generation-monitor-check ok: mode marker, routing snapshot, UTF-8, buffering, rotation, fail-open, split-token redaction, bounded per-channel state, source fidelity, overlapping HTTP, cancellation, native and server lifecycle')
})().catch(error => { console.error(error); process.exitCode = 1 })
