/**
 * What the on-device model is shown of the phone functions a search found. The search's call hint is always
 * `sdk.call("target", [], ...)` (VeraIntentIndex.ets), also for a function whose description says which parameters it
 * requires, so the line a model is most likely to copy leaves them out. Here the required ones are written into it, as the
 * flat [name, value, ...] list sdk.call takes: `sdk.call("target", ["switchFlag", "<switchFlag>"], ...)`.
 *
 * Only on the way to the model on the phone (LocalModel.ets), as with LocalSignatures.ets: what the cloud is sent does not
 * change. vera-tuning's tools/render-local.js calls the same function, so an example is what the phone sends. Pure:
 * tools/vera-harness/local-call-hints-check.js.
 */

const CALL: string = 'sdk.call('
const DESCRIPTION: string = 'description'
// The hint sits in a JSON string, so its quotes carry one more level of escaping than the keys around it.
const PARAMETERS: string = 'parameters -- '
const REQUIRED: string = '(required)'
/** A hint is one search result's: its description is this near before it at most. */
const REACH: number = 6000

/** The parameters a description says are required, in its order. */
export function requiredParameters(description: string): string[] {
  let at = description.indexOf(PARAMETERS)
  if (at < 0) { return [] }
  let text = description.substring(at + PARAMETERS.length)
  // "name: type, one of: a b -- words (required); name: ..."; words may hold a semicolon, so a parameter starts where a
  // name and one of the types a hint is written with do.
  let start = new RegExp('(^|; )([A-Za-z_][A-Za-z0-9_.]*): (string|int|integer|long|float|double|number|boolean|bool|object|array|enum)', 'g')
  let names: string[] = []
  let froms: number[] = []
  let m = start.exec(text)
  while (m !== null) {
    names.push(m[2])
    froms.push(m.index)
    m = start.exec(text)
  }
  let out: string[] = []
  for (let i = 0; i < names.length; i++) {
    let end = i + 1 < froms.length ? froms[i + 1] : text.length
    if (text.substring(froms[i], end).indexOf(REQUIRED) >= 0) { out.push(names[i]) }
  }
  return out
}

/** `text` with the required parameters written into each call hint that leaves them out. */
export function withCallArguments(text: string): string {
  let out = ''
  let from = 0
  while (true) {
    let at = text.indexOf(CALL, from)
    if (at < 0) { return out + text.substring(from) }
    let i = at + CALL.length
    // A result is JSON inside the request, escaped as often as it was nested: the backslashes before a quote.
    let quoteStart = i
    while (i < text.length && text.charAt(i) === '\\') { i++ }
    let quote = text.substring(quoteStart, i + 1)
    let empty = text.charAt(i) === '"' ? text.indexOf(quote + ', []', i + 1) : -1
    let targetEnd = empty
    if (targetEnd < 0 || targetEnd - i > 300 || text.substring(i + 1, targetEnd).indexOf('"') >= 0) {
      out += text.substring(from, at + CALL.length)
      from = at + CALL.length
      continue
    }
    // The result's own "description" key, with the quotes of its depth: a parameter may be called description too. No
    // escaping at all and the call is in a program, not in a result.
    let depth = (quoteStart < i) ? (i - quoteStart - 1) / 2 : -1
    let keyQuote = depth >= 0 && Number.isInteger(depth) ? '\\'.repeat(depth) + '"' : ''
    let before = keyQuote.length > 0 ? text.lastIndexOf(keyQuote + DESCRIPTION + keyQuote + ':', at) : -1
    let names: string[] = before >= 0 && before >= at - REACH && before >= from - 1 ? requiredParameters(text.substring(before, at)) : []
    let list = targetEnd + quote.length + 2
    out += text.substring(from, list)
    let args = ''
    for (let name of names) { args += (args.length > 0 ? ', ' : '') + quote + name + quote + ', ' + quote + '<' + name + '>' + quote }
    out += '[' + args + ']'
    from = list + 2
  }
}

/** The messages with every hint in them written out; the same array when none changes. */
export function withCallHints(messages: Record<string, Object>[]): Record<string, Object>[] {
  let changed = false
  let out: Record<string, Object>[] = []
  for (let m of messages) {
    let content = m['content']
    let made = typeof content === 'string' ? withCallArguments(content as string) : ''
    if (typeof content !== 'string' || made === content) { out.push(m); continue }
    let copy: Record<string, Object> = {}
    for (let key of Object.keys(m)) { copy[key] = m[key] }
    copy['content'] = made
    out.push(copy)
    changed = true
  }
  return changed ? out : messages
}
