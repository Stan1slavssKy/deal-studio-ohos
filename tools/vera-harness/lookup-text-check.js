// lookupText (agent/AgentHost.ets): the phone functions a writer is shown for a need. The SDK's results come first, then the
// intents', within LOOKUP_CHARS, cut after the last record that fits whole, so every answer shown is valid JSON.
'use strict'
const assert = require('node:assert/strict')
const {loadVera} = require('./source-loader')
const {lookupText, LOOKUP_CHARS} = loadVera('agent/AgentHost')

const answer = (n, size, key) => JSON.stringify({results: Array.from({length: n}, (_, i) => ({[key]: key + i, d: 'x'.repeat(size)}))})
const parts = text => Object.fromEntries(text.split(/\n(?=find_intent_function:\n)/).map(p => {
  const at = p.indexOf(':\n'); return [p.slice(0, at), JSON.parse(p.slice(at + 2)).results]
}))

// Both fit: both shown whole, SDK first.
let t = lookupText(answer(3, 50, 'target'), answer(2, 50, 'call'))
assert.ok(t.startsWith('find_sdk_function:\n'))
assert.deepEqual(Object.keys(parts(t)), ['find_sdk_function', 'find_intent_function'])
assert.equal(parts(t).find_intent_function.length, 2)

// The cut falls in the intents: the SDK whole, the intents up to the last whole record, never past the limit.
t = lookupText(answer(16, 300, 'target'), answer(16, 300, 'call'))
assert.ok(t.length <= LOOKUP_CHARS)
assert.equal(parts(t).find_sdk_function.length, 16)
const intents = parts(t).find_intent_function.length
assert.ok(intents > 0 && intents < 16)
assert.ok(t.length + 330 > LOOKUP_CHARS, 'one more record would not have fit')

// The cut falls in the SDK's answer: no intents after it.
t = lookupText(answer(16, 700, 'target'), answer(4, 50, 'call'))
assert.ok(t.length <= LOOKUP_CHARS)
assert.deepEqual(Object.keys(parts(t)), ['find_sdk_function'])
assert.ok(parts(t).find_sdk_function.length < 16)

// An answer with nothing shown is left out rather than shown as found nothing.
assert.equal(lookupText('{"results":[]}', answer(1, 10, 'call')), 'find_intent_function:\n' + answer(1, 10, 'call'))
assert.equal(lookupText(answer(1, LOOKUP_CHARS, 'target'), answer(1, 10, 'call')), '')
assert.equal(lookupText('{"results":[]}', '{"results":[]}'), '')

console.log('lookup-text-check: ok')
