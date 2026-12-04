/**
 * What the phone's function search (find_intent_function, find_sdk_function: DeepSeekEngine.discoveryToolResult) needs,
 * made ready once a process: the indexes (VeraDiscovery.ets), the embedding model -- downloaded on the first start --
 * and the vectors of the SDK, of celia and of this phone's intents. A search waits for all of it and hears how far it
 * has got (searchReady); there is no second way to search.
 */
import { common } from '@kit.AbilityKit'
import { fileIo as fs } from '@kit.CoreFileKit'
import { request } from '@kit.BasicServicesKit'
import { loadDiscovery } from './VeraDiscovery'
import { loadEmbeddingModel, embedModelExists, embedModelPath, modelSupportNote, EMBED_MODEL_URL } from './VeraEmbeddings'
import { loadSdkEmbeddings } from './VeraSdkEmbeddingCache'
import { loadIntentEmbeddings } from './VeraIntentEmbeddingCache'
import { loadCeliaIntentEmbeddings } from './VeraCeliaIntentEmbeddingCache'
import { OperationCancellation, cancellationError, throwIfCancelled } from './OperationCancellation'

export type SearchStatusListener = (status: string) => void

let started: common.Context | null = null
let search: Promise<void> | null = null
let status: string = ''
let listeners: SearchStatusListener[] = []

/** What the search is waiting for, for whoever waits on it; '' once it is ready. */
function say(text: string): void {
  if (text === status) { return }
  status = text
  for (let listener of listeners.slice()) {
    try { listener(text) } catch (_e) {}
  }
}

/** The model, fetched into a .part file and renamed only when whole, so a cut download is never taken for the model. */
async function downloadModel(context: common.Context): Promise<void> {
  let path = embedModelPath(context.filesDir)
  let part = path + '.part'
  try { fs.mkdirSync(context.filesDir + '/models', true) } catch (_e) {}  // there already
  try { fs.unlinkSync(part) } catch (_e) {}  // nothing left from an earlier try
  say('Downloading the search model')
  console.info('VERA-CAPABILITIES downloading the search model (one-time, ~236 MB)')
  let task = await request.downloadFile(context, { url: EMBED_MODEL_URL, filePath: part })
  await new Promise<void>((resolve, reject) => {
    task.on('progress', (received: number, total: number): void => {
      if (total > 0) { say('Downloading the search model ' + Math.floor(received * 100 / total).toString() + '%') }
    })
    task.on('complete', (): void => { resolve() })
    task.on('fail', (err: number): void => { reject(new Error('the search model did not download, code ' + err.toString())) })
  })
  fs.renameSync(part, path)
}

async function prepare(context: common.Context): Promise<void> {
  let startedAt = Date.now()
  await loadDiscovery(context.filesDir, context.resourceManager)
  if (!embedModelExists(context.filesDir)) { await downloadModel(context) }
  say('Loading the search model')
  if (!await loadEmbeddingModel(context.filesDir)) {
    throw new Error('the search model did not load. ' + modelSupportNote())
  }
  await Promise.all([
    loadSdkEmbeddings(context.resourceManager),
    loadCeliaIntentEmbeddings(context.resourceManager),
    loadIntentEmbeddings(context.filesDir, context.resourceManager, say)
  ])
  console.info('VERA-CAPABILITIES search ready in ' + (Date.now() - startedAt).toString() + ' ms')
  say('')
}

/** The preparation, started once; started again by the next search after one that failed (a download cut off). */
function begin(): Promise<void> {
  if (search === null) {
    let running = prepare(started!)
    search = running
    running.catch((e: Error): void => {
      search = null
      say('')
      console.warn('VERA-CAPABILITIES the phone\'s functions cannot be searched: ' + e.message)
    })
  }
  return search!
}

/**
 * Starts getting the search ready, in the background; resolves when the indexes are read (the registry, the SDK index,
 * celia's), which generation reads before it starts. Chat and Generate both call it when they open.
 */
export function ensureCapabilities(context: common.Context): Promise<void> {
  started = context
  begin()
  return loadDiscovery(context.filesDir, context.resourceManager)
}

/**
 * Resolves when the phone's functions can be searched, after the first start's download too; `onStatus` hears what it
 * is waiting for meanwhile ('' once ready). Throws why it cannot, and cancellationError() when cancelled.
 */
export async function searchReady(onStatus?: SearchStatusListener, cancellation?: OperationCancellation): Promise<void> {
  throwIfCancelled(cancellation)
  if (started === null) { throw new Error('the phone\'s function search was never started (ensureCapabilities)') }
  let ready = begin()
  let listener: SearchStatusListener = onStatus !== undefined ? onStatus : (_status: string): void => {}
  if (status.length > 0) { listener(status) }
  listeners.push(listener)
  let unregister: () => void = (): void => {}
  try {
    await new Promise<void>((resolve, reject) => {
      if (cancellation !== undefined) { unregister = cancellation.onCancel((): void => { reject(cancellationError()) }) }
      ready.then(resolve, reject)
    })
  } finally {
    unregister()
    listeners = listeners.filter((l: SearchStatusListener): boolean => l !== listener)
  }
}
