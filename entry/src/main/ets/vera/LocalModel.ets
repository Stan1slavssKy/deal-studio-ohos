/**
 * The on-device model in place of the cloud: vera-tuning's Qwen3.5-0.8B, fine-tuned on the app's own requests
 * (github.com/egavrin/vera-tuning, release vera-qwen3.5-0.8b-epoch2; LOCAL_MODEL below), run by llama.cpp on the
 * phone's CPU. The release before it, Qwen2.5-Coder-0.5B, is described beside it and reads the other chat template.
 *
 * It answers the very chat-completions requests the cloud would have got, so nothing above the transport changes:
 * DeepSeekEngine, VeraChat, VeraAsk and VeraLive build their payload as before and, when `--ps localModel 1` is set
 * (SettingsStore.useLocalModel), hand it here instead of POSTing it. The payload's messages and tools are rendered in
 * the model's own chat template (QwenTemplate.ets, checked against the training renderer), the reply is written by
 * llamaChatRun (napi_llama.cpp, llama_chat.h) and comes back in the shape the caller already reads: SSE lines for a
 * streaming caller, the response body for the others. Tool calls are read out of the reply's <tool_call> blocks.
 *
 * One model, one context: requests queue and run one at a time, and a request that begins like the one before (the
 * same system prompt, the same program) decodes only what follows the shared part (for Qwen3.5, whose layers are mostly
 * recurrent, up to the last checkpoint inside it: llama_chat.h). Cancelling the request being
 * written stops it between tokens; a cancelled request still waiting never starts.
 *
 * A release may have LoRA adapters over its model ('refine', 'repair': LocalModelRelease.adapters). Which one a request is
 * answered with is read off the request, as vera-tuning reads an example into its set (adapterFor): one changes what
 * exists, one mends what failed, and the model alone answers the rest. llama_chat.h keeps no prompt across a change of
 * adapter, so the first repair after a section reads its whole prompt again.
 *
 * The model file (529 MB) is not in the HAP, nor are its adapters. downloadLocalModel fetches them once from the release
 * into {filesDir}/models and checks the size and SHA-256 of each before any is used.
 */

import { common } from '@kit.AbilityKit'
import { request } from '@kit.BasicServicesKit'
import { cryptoFramework } from '@kit.CryptoArchitectureKit'
import { fileIo as fs } from '@kit.CoreFileKit'
import { nativeChatInit, nativeChatRun, nativeChatStop, NativeChatReply } from './LlamaEngine'
import { localMessages, describeRequest } from './LocalPrompt'
import { withSignatures } from './LocalSignatures'
import { withCallHints } from './LocalCallHints'
import { renderQwenPrompt, parseQwenReply, renderQwen35Prompt, parseQwen35Reply, shownSoFar, QwenReply } from './QwenTemplate'
import { LOCAL_MODEL_NAME } from './SettingsStore'
import { OperationCancellation, isCancelled, cancellationError, throwIfCancelled } from './OperationCancellation'

/** A file of a release beside its model: an adapter, named as llamaChatRun knows it ('refine' or 'repair'). */
export class LocalModelAdapter {
  name: string = ''
  bytes: number = 0
  sha256: string = ''
  file: string = ''
  url: string = ''
}

/** A release of vera-tuning's model: where its GGUF is, how to check it, and which chat template it was trained in. */
export class LocalModelRelease {
  /** The release tag, and the model's name wherever one is shown or recorded (SettingsStore.LOCAL_MODEL_NAME). */
  name: string = ''
  /** 'qwen2.5' or 'qwen3.5': the base model's template (QwenTemplate.ets). */
  template: string = ''
  label: string = ''
  bytes: number = 0
  sha256: string = ''
  file: string = ''
  url: string = ''
  /** Over this very model: another model's are refused when they load. Empty when it answers every request by itself. */
  adapters: LocalModelAdapter[] = []
}

function release(name: string, template: string, label: string, bytes: number, sha256: string): LocalModelRelease {
  let r = new LocalModelRelease()
  r.name = name
  r.template = template
  r.label = label
  r.bytes = bytes
  r.sha256 = sha256
  r.file = name + '-Q4_K_M.gguf'
  r.url = 'https://github.com/egavrin/vera-tuning/releases/download/' + name + '/' + r.file
  return r
}

/**
 * The release with an adapter: vera-tuning's train/run.sh writes refine-lora.gguf and repair-lora.gguf. Chain it onto the release
 * that has them: withAdapter(release(...), 'refine', 20467968, 'sha256').
 */
export function withAdapter(r: LocalModelRelease, name: string, bytes: number, sha256: string): LocalModelRelease {
  let a = new LocalModelAdapter()
  a.name = name
  a.bytes = bytes
  a.sha256 = sha256
  a.file = r.name + '-' + name + '-lora.gguf'
  a.url = 'https://github.com/egavrin/vera-tuning/releases/download/' + r.name + '/' + name + '-lora.gguf'
  r.adapters.push(a)
  return r
}

export const QWEN35_08B: LocalModelRelease = release('vera-qwen3.5-0.8b-epoch2', 'qwen3.5', 'Fine-tuned Qwen3.5 0.8B',
  529296768, '2c062aa45d4ceae6f9f88f659522dfaebbca73cc20423b19afc56c29f8b16c16')
export const QWEN25_05B: LocalModelRelease = release('vera-qwen2.5-coder-0.5b-epoch5', 'qwen2.5',
  'Fine-tuned Qwen2.5-Coder 0.5B', 397807392, 'f0d9cd1b61bdfb62a6e1deced633042bdb78b43b15ac5f9c8366340b5ca8071e')
/** The model the phone uses. */
export const LOCAL_MODEL: LocalModelRelease = QWEN35_08B
export const LOCAL_MODEL_FILE: string = LOCAL_MODEL.file
export const LOCAL_MODEL_URL: string = LOCAL_MODEL.url
export const LOCAL_MODEL_BYTES: number = LOCAL_MODEL.bytes
export const LOCAL_MODEL_SHA256: string = LOCAL_MODEL.sha256

/** The model's download size, as people read it: '529 MB'. */
export function localModelSize(): string {
  let bytes = LOCAL_MODEL_BYTES
  for (let a of LOCAL_MODEL.adapters) { bytes += a.bytes }
  return Math.round(bytes / 1e6).toString() + ' MB'
}

function renderPrompt(messages: Record<string, Object>[], tools: Object[] | null): string {
  return LOCAL_MODEL.template === 'qwen3.5' ? renderQwen35Prompt(messages, tools) : renderQwenPrompt(messages, tools)
}

function parseReply(text: string, tools: Object[] | null): QwenReply {
  return LOCAL_MODEL.template === 'qwen3.5' ? parseQwen35Reply(text, tools) : parseQwenReply(text)
}
/** The longest request the model was trained on (vera-tuning, --max-len). */
const N_CTX: number = 16384
/** Six of the phone's fourteen cores: as many as there are fast ones, leaving the slow four and the UI alone. */
const N_THREADS: number = 6
const DEFAULT_MAX_TOKENS: number = 4096

let filesDirectory: string = ''
let loading: Promise<boolean> | null = null
let queueTail: Promise<void> = Promise.resolve()
let runningId: number = 0
let nextId: number = 0
let lastStatus: string = ''

/** Called once from EntryAbility, before any request. */
export function initLocalModel(filesDir: string): void { filesDirectory = filesDir }

export function localModelPath(): string { return filesDirectory + '/models/' + LOCAL_MODEL_FILE }

function adapterPath(a: LocalModelAdapter): string { return filesDirectory + '/models/' + a.file }

function wholeFile(path: string, bytes: number): boolean {
  try { return fs.statSync(path).size === bytes } catch (_e) { return false }
}

/** The files are there and whole (downloadLocalModel checked their hashes before they were given these names). */
export function localModelPresent(): boolean {
  if (filesDirectory.length === 0 || !wholeFile(localModelPath(), LOCAL_MODEL_BYTES)) { return false }
  for (let a of LOCAL_MODEL.adapters) {
    if (!wholeFile(adapterPath(a), a.bytes)) { return false }
  }
  return true
}

/**
 * The adapter a request is answered with, '' for the model alone: 'refine' when it asks for a change of what exists, 'repair'
 * when it quotes a failure (describeRequest, which vera-tuning's export sorts its examples by too), and only when the release
 * has that one.
 */
export function adapterFor(messages: Record<string, Object>[], known: LocalModelAdapter[] = LOCAL_MODEL.adapters): string {
  let user = ''
  for (let m of messages) {
    if (m['role'] === 'user' && typeof m['content'] === 'string') { user = m['content'] as string }
  }
  let system = messages.length > 0 && messages[0]['role'] === 'system' && typeof messages[0]['content'] === 'string' ? messages[0]['content'] as string : ''
  let turn = describeRequest(system, user).turn
  for (let a of known) {
    if (a.name === turn) { return a.name }
  }
  return ''
}

/**
 * {filesDir}/vera/local-live.txt: every request's ask and the reply as it is being written, for watching the model work:
 *   hdc file recv /data/app/el2/100/base/com.vera.probe.dyn/haps/entry/files/vera/local-live.txt
 * Started again when it passes LIVE_MAX_BYTES. local-prompt.txt beside it holds the last request's whole prompt, in the
 * chat template, as the model reads it. ./local-live.sh on the computer shows both.
 */
const LIVE_MAX_BYTES: number = 4 * 1024 * 1024
let livePending: string = ''

function livePath(): string { return filesDirectory + '/vera/local-live.txt' }

function writePrompt(prompt: string): void {
  if (filesDirectory.length === 0) { return }
  try {
    let file = fs.openSync(filesDirectory + '/vera/local-prompt.txt', fs.OpenMode.WRITE_ONLY | fs.OpenMode.CREATE | fs.OpenMode.TRUNC)
    fs.writeSync(file.fd, prompt)
    fs.closeSync(file)
  } catch (_e) {}
}

function liveWrite(text: string, flush: boolean): void {
  livePending += text
  if (filesDirectory.length === 0 || (!flush && livePending.length < 200)) { return }
  let out = livePending
  livePending = ''
  try {
    let mode = fs.OpenMode.WRITE_ONLY | fs.OpenMode.CREATE | fs.OpenMode.APPEND
    try { if (fs.statSync(livePath()).size > LIVE_MAX_BYTES) { mode = fs.OpenMode.WRITE_ONLY | fs.OpenMode.CREATE | fs.OpenMode.TRUNC } } catch (_e) {}
    let file = fs.openSync(livePath(), mode)
    fs.writeSync(file.fd, out)
    fs.closeSync(file)
  } catch (_e) {}
}

/**
 * What a request asks, for the live file: a header with what kind of request it is, the system prompt's opening, the
 * last message, and the failure a repair quotes, each under a marker line ./local-live.sh draws a frame for:
 *   ======== request N · kind · turn · time · prompt chars · token limit
 *   --- system: / --- user: / --- problem: / --- reply:   ...   --- end: finish, tokens, times
 */
function liveAsk(id: number, messages: Record<string, Object>[], prompt: string, maxTokens: number): string {
  let text = (m: Record<string, Object>): string => typeof m['content'] === 'string' ? m['content'] as string : ''
  let head = (c: string, n: number): string => c.length > n ? c.substring(0, n) + ' [... ' + (c.length - n).toString() + ' more chars]' : c
  let system = messages.length > 0 && messages[0]['role'] === 'system' ? text(messages[0]) : ''
  let user = ''
  for (let m of messages) {
    if (m['role'] === 'user') { user = text(m) }
  }
  let kind = describeRequest(system, user)
  let lines: string[] = ['', '======== request ' + id.toString() + ' · ' + kind.kind + ' · ' + kind.turn + ' · ' +
    new Date().toISOString().substring(11, 19) + ' · prompt ' + prompt.length.toString() + ' chars · up to ' +
    maxTokens.toString() + ' tokens']
  if (system.length > 0) { lines.push('--- system: ' + head(system, 300)) }
  if (messages.length > 0) {
    let last = messages[messages.length - 1]
    if (last !== messages[0]) { lines.push('--- ' + String(last['role']) + ': ' + head(text(last), 1500)) }
  }
  if (kind.problem.length > 0) { lines.push('--- problem:', head(kind.problem, 3000)) }
  lines.push('--- reply:', '')
  return lines.join('\n')
}

let cloudTurns: number = 0

/**
 * A request the cloud answered while the model on the phone answers the rest (DeepSeekEngine's CLOUD_ONLY: the plan),
 * written to the live file in the same frame, so ./local-live.sh shows the whole run.
 */
export function liveCloudTurn(kind: string, model: string, messages: Record<string, Object>[], reply: string,
    inputTokens: number, cachedTokens: number, outputTokens: number, ms: number, finish: string): void {
  let ask = liveAsk(0, messages, '', 0)
  let header = '======== cloud ' + (++cloudTurns).toString() + ' · ' + kind + ' (' + model + ', cloud) · first · ' +
    new Date().toISOString().substring(11, 19)
  let lines = ask.split('\n')
  let at = lines.findIndex((l: string): boolean => l.startsWith('======== '))
  if (at >= 0) { lines[at] = header }
  liveWrite(lines.join('\n') + reply + '\n--- end: ' + (finish.length > 0 ? finish : 'stop') + ', ' + inputTokens.toString() +
    ' tokens in (' + cachedTokens.toString() + ' cached), ' + outputTokens.toString() + ' out, ' + ms.toString() + ' ms\n', true)
}

/** A line for the status bar: what the on-device model is doing, '' before it was asked for anything. */
export function localModelStatus(): string { return lastStatus }

/** What one request came back with, besides the text. */
export class LocalCompletion {
  content: string = ''
  reply: QwenReply = new QwenReply()
  /** 'stop', 'length' or 'tool_calls', as chat-completions says it. */
  finishReason: string = ''
  inputTokens: number = 0
  cachedTokens: number = 0
  outputTokens: number = 0
  prefillMs: number = 0
  decodeMs: number = 0
}

function ensureLoaded(): Promise<boolean> {
  if (loading !== null) { return loading }
  if (!localModelPresent()) {
    return Promise.reject(new Error('The on-device model is not on this phone yet (' + LOCAL_MODEL_FILE +
      '); it downloads on the first start with --ps localModel 1'))
  }
  let config: Record<string, Object> = {}
  config['model_path'] = localModelPath()
  config['n_ctx'] = N_CTX
  config['n_threads'] = N_THREADS
  for (let a of LOCAL_MODEL.adapters) { config[a.name + '_path'] = adapterPath(a) }
  lastStatus = 'Loading the on-device model'
  let started = Date.now()
  let p = nativeChatInit(JSON.stringify(config)).then((ok: boolean): boolean => {
    lastStatus = ok ? 'On-device model loaded in ' + (Date.now() - started).toString() + ' ms' : 'The on-device model did not load'
    console.info('VERA-LOCAL ' + lastStatus)
    if (!ok) { loading = null }
    return ok
  })
  loading = p
  return p
}

function numberOr(payload: Record<string, Object>, key: string, fallback: number): number {
  let v = payload[key]
  return typeof v === 'number' ? v as number : fallback
}

/** Runs `job` after every request queued before it; the queue goes on whether it succeeds or not. */
function enqueue<T>(job: () => Promise<T>): Promise<T> {
  let result = queueTail.then(job)
  queueTail = result.then((): void => {}, (): void => {})
  return result
}

/**
 * One chat-completions request, answered on the phone. `onShown` gets the reply's text as it is written, never a tool
 * call; the result holds all of it. Throws when the model is missing or fails, and cancellationError() when cancelled.
 */
export function localChat(payload: Record<string, Object>, onShown: (piece: string) => void,
    cancellation?: OperationCancellation): Promise<LocalCompletion> {
  let id = ++nextId
  return enqueue<LocalCompletion>(async (): Promise<LocalCompletion> => {
    throwIfCancelled(cancellation)
    let ok = await ensureLoaded()
    if (!ok) { throw new Error('The on-device model did not load') }
    throwIfCancelled(cancellation)
    // The system prompt as the model was trained with it: the language cut out (LocalPrompt.ets), and in its place the
    // signatures this request may need (LocalSignatures.ets).
    // And the phone functions found for it with the parameters they require (LocalCallHints.ets).
    let messages = withCallHints(withSignatures(localMessages(payload['messages'] as Record<string, Object>[])))
    let tools = Array.isArray(payload['tools']) ? payload['tools'] as Object[] : null
    let toolsCallable = tools !== null && payload['tool_choice'] !== 'none'
    let params: Record<string, Object> = {}
    params['prompt'] = renderPrompt(messages, tools)
    params['adapter'] = adapterFor(messages)
    params['max_tokens'] = Math.max(1, Math.round(numberOr(payload, 'max_tokens', DEFAULT_MAX_TOKENS)))
    params['temperature'] = numberOr(payload, 'temperature', 0.2)
    params['top_p'] = numberOr(payload, 'top_p', 0.95)
    // A new seed each request: a caller that asks again (a second attempt) expects another answer, as the cloud gives.
    params['seed'] = typeof payload['seed'] === 'number' ? payload['seed'] as number : Math.floor(Math.random() * 2147483647)
    let written = ''
    let shown = 0
    let settled = false
    let unregister = cancellation !== undefined
      ? cancellation.onCancel((): void => { if (runningId === id) { nativeChatStop() } }) : (): void => {}
    runningId = id
    lastStatus = 'On-device model writing'
    liveWrite(liveAsk(id, messages, params['prompt'] as string, params['max_tokens'] as number), true)
    writePrompt(params['prompt'] as string)
    let native: NativeChatReply
    try {
      native = await nativeChatRun(JSON.stringify(params), (piece: string): void => {
        if (settled) { return }
        written += piece
        liveWrite(piece, false)
        let upTo = shownSoFar(written)
        if (upTo > shown) {
          onShown(written.substring(shown, upTo))
          shown = upTo
        }
      })
    } finally {
      settled = true
      runningId = 0
      unregister()
    }
    liveWrite('\n--- end: ' + native.finish + ', ' + native.inputTokens.toString() + ' tokens in (' +
      native.cachedTokens.toString() + ' kept, prefill ' + Math.round(native.prefillMs).toString() + ' ms), ' +
      native.outputTokens.toString() + ' out (' + Math.round(native.decodeMs).toString() + ' ms' +
      (native.decodeMs > 0 ? ', ' + (native.outputTokens * 1000 / native.decodeMs).toFixed(1) + ' tok/s' : '') + ')' +
      (native.error.length > 0 ? ', ' + native.error : '') + '\n', true)
    if (native.finish === 'cancelled' || isCancelled(cancellation)) { throw cancellationError() }
    if (native.finish === 'error') {
      lastStatus = 'On-device model: ' + native.error
      throw new Error('On-device model: ' + native.error)
    }
    let out = new LocalCompletion()
    out.reply = parseReply(native.text, tools)
    // With calls, the text is what lies outside them; without, the reply as written.
    out.content = out.reply.toolCalls.length > 0 ? out.reply.content : native.text
    if (!toolsCallable) {
      // Tools were shown but not offered this round: a call the model wrote anyway is dropped, its text kept.
      out.reply.toolCalls = []
    }
    // The text not yet shown: the tail, or nothing when what was shown is not how the text begins.
    let before = written.substring(0, shown)
    if (out.content.length > shown && out.content.startsWith(before)) { onShown(out.content.substring(shown)) }
    out.finishReason = out.reply.toolCalls.length > 0 ? 'tool_calls' : (native.finish === 'length' ? 'length' : 'stop')
    out.inputTokens = native.inputTokens
    out.cachedTokens = native.cachedTokens
    out.outputTokens = native.outputTokens
    out.prefillMs = native.prefillMs
    out.decodeMs = native.decodeMs
    lastStatus = 'On-device model: ' + native.inputTokens.toString() + ' tokens in (' + native.cachedTokens.toString() +
      ' kept), ' + native.outputTokens.toString() + ' out, ' + Math.round(native.prefillMs + native.decodeMs).toString() + ' ms'
    console.info('VERA-LOCAL ' + lastStatus)
    return out
  })
}

function usageOf(c: LocalCompletion): Record<string, Object> {
  let usage: Record<string, Object> = {}
  usage['prompt_tokens'] = c.inputTokens
  usage['completion_tokens'] = c.outputTokens
  usage['total_tokens'] = c.inputTokens + c.outputTokens
  usage['prompt_cache_hit_tokens'] = c.cachedTokens
  return usage
}

function toolCallsOf(c: LocalCompletion, streamed: boolean): Object[] {
  let calls: Object[] = []
  for (let i = 0; i < c.reply.toolCalls.length; i++) {
    let fn: Record<string, Object> = {}
    fn['name'] = c.reply.toolCalls[i].name
    fn['arguments'] = c.reply.toolCalls[i].arguments
    let call: Record<string, Object> = {}
    if (streamed) { call['index'] = i }
    call['id'] = 'call_local_' + i.toString()
    call['type'] = 'function'
    call['function'] = fn
    calls.push(call)
  }
  return calls
}

function sseLine(delta: Record<string, Object> | null, finish: string, usage: Record<string, Object> | null): string {
  let chunk: Record<string, Object> = {}
  let choices: Object[] = []
  if (delta !== null || finish.length > 0) {
    let choice: Record<string, Object> = {}
    choice['index'] = 0
    let empty: Record<string, Object> = {}
    choice['delta'] = delta !== null ? delta : empty
    if (finish.length > 0) { choice['finish_reason'] = finish }
    choices.push(choice)
  }
  chunk['choices'] = choices
  if (usage !== null) { chunk['usage'] = usage }
  return 'data: ' + JSON.stringify(chunk)
}

/**
 * A streaming request, its answer handed to `onLine` as the SSE lines the cloud would have sent (without the newline):
 * content as it is written, then the tool calls, the finish reason and the usage, then `data: [DONE]`.
 */
export async function localChatStream(payload: Record<string, Object>, onLine: (line: string) => void,
    cancellation?: OperationCancellation): Promise<LocalCompletion> {
  let c = await localChat(payload, (piece: string): void => {
    let delta: Record<string, Object> = {}
    delta['content'] = piece
    onLine(sseLine(delta, '', null))
  }, cancellation)
  if (c.reply.toolCalls.length > 0) {
    let delta: Record<string, Object> = {}
    delta['tool_calls'] = toolCallsOf(c, true)
    onLine(sseLine(delta, '', null))
  }
  onLine(sseLine(null, c.finishReason, null))
  onLine(sseLine(null, '', usageOf(c)))
  onLine('data: [DONE]')
  return c
}

/** A request answered all at once: the response body the cloud would have sent. */
export async function localChatBody(payload: Record<string, Object>, cancellation?: OperationCancellation): Promise<string> {
  let c = await localChat(payload, (_piece: string): void => {}, cancellation)
  let message: Record<string, Object> = {}
  message['role'] = 'assistant'
  message['content'] = c.content
  if (c.reply.toolCalls.length > 0) { message['tool_calls'] = toolCallsOf(c, false) }
  let choice: Record<string, Object> = {}
  choice['index'] = 0
  choice['message'] = message
  choice['finish_reason'] = c.finishReason
  let body: Record<string, Object> = {}
  body['model'] = LOCAL_MODEL_NAME
  body['choices'] = [choice]
  body['usage'] = usageOf(c)
  return JSON.stringify(body)
}

async function sha256Of(path: string): Promise<string> {
  let md = cryptoFramework.createMd('SHA256')
  let file = fs.openSync(path, fs.OpenMode.READ_ONLY)
  try {
    let buffer = new ArrayBuffer(4 * 1024 * 1024)
    let offset = 0
    while (true) {
      let n = fs.readSync(file.fd, buffer, { offset: offset })
      if (n <= 0) { break }
      await md.update({ data: new Uint8Array(buffer.slice(0, n)) })
      offset += n
    }
  } finally {
    fs.closeSync(file)
  }
  let digest = await md.digest()
  let hex: string[] = []
  for (let i = 0; i < digest.data.length; i++) {
    let b = digest.data[i]
    hex.push((b < 16 ? '0' : '') + b.toString(16))
  }
  return hex.join('')
}

let downloading: Promise<boolean> | null = null

/**
 * Fetches the model file and its adapters once, checks them and puts them in place; true when they are there afterwards. A second call while
 * one is running waits for it. `onStatus` hears the progress.
 */
export function downloadLocalModel(context: common.Context, onStatus: (status: string) => void): Promise<boolean> {
  if (localModelPresent()) { return Promise.resolve(true) }
  if (downloading !== null) { return downloading }
  let say = (s: string): void => { lastStatus = s; onStatus(s); console.info('VERA-LOCAL ' + s) }
  let fetchFile = async (url: string, path: string, bytes: number, sha256: string): Promise<void> => {
    let part = path + '.part'
    try { fs.unlinkSync(part) } catch (_e) {}
    try {
      let task = await request.downloadFile(context, { url: url, filePath: part })
      task.on('progress', (received: number, total: number): void => {
        if (total > 0) { lastStatus = 'Downloading the on-device model ' + Math.floor(received * 100 / total).toString() + '%' }
      })
      await new Promise<void>((resolve, reject) => {
        task.on('complete', (): void => { resolve() })
        task.on('fail', (err: number): void => { reject(new Error('download failed, code ' + err.toString())) })
      })
      let size = fs.statSync(part).size
      if (size !== bytes) { throw new Error('the file is ' + size.toString() + ' bytes, not ' + bytes.toString()) }
      say('Checking the on-device model')
      let hash = await sha256Of(part)
      if (hash !== sha256) { throw new Error('its SHA-256 is ' + hash + ', not the release\'s') }
      fs.renameSync(part, path)
    } catch (e) {
      try { fs.unlinkSync(part) } catch (_e) {}
      throw e as Error
    }
  }
  let run = async (): Promise<boolean> => {
    let dir = filesDirectory + '/models'
    try { fs.mkdirSync(dir, true) } catch (_e) {}
    say('Downloading the on-device model (' + localModelSize() + ')')
    try {
      if (!wholeFile(localModelPath(), LOCAL_MODEL_BYTES)) {
        await fetchFile(LOCAL_MODEL_URL, localModelPath(), LOCAL_MODEL_BYTES, LOCAL_MODEL_SHA256)
      }
      for (let a of LOCAL_MODEL.adapters) {
        if (!wholeFile(adapterPath(a), a.bytes)) { await fetchFile(a.url, adapterPath(a), a.bytes, a.sha256) }
      }
      say('On-device model downloaded')
      return true
    } catch (e) {
      say('The on-device model did not download: ' + (e as Error).message)
      return false
    } finally {
      downloading = null
    }
  }
  downloading = run()
  return downloading
}
