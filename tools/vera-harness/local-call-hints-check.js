// The required parameters in the call hints the on-device model is shown (LocalCallHints.ets). No device.
//
//   node tools/vera-harness/local-call-hints-check.js
'use strict'
const assert = require('node:assert/strict')
const {loadVera} = require('./source-loader')
const H = loadVera('LocalCallHints')
let checks = 0
const check = (what, body) => { body(); checks++ }

const description = 'Sends a message., parameters -- contactId: string -- 联系人id (required); chatType: string, one of: single group -- kind; one of two (required); note: string -- optional words'
check('the required ones are named, in order, and only those', () => assert.deepEqual(H.requiredParameters(description), ['contactId', 'chatType']))
check('no parameters, none', () => assert.deepEqual(H.requiredParameters('Opens a page'), []))
check('a semicolon inside the words does not start a parameter', () =>
  assert.deepEqual(H.requiredParameters('x, parameters -- a: string -- first; then second (required)'), ['a']))
const result = JSON.stringify({results: [{kind: 'celia', description, call: 'sdk.call("com.app/Send", [], "yourHandlerName", "background")'},
  {kind: 'raw', description: 'Opens a page', call: 'sdk.call("com.app/Open", [], "yourHandlerName", "foreground")'}]})
check('a hint is filled, one with no required parameters stays', () => {
  const made = JSON.parse(H.withCallArguments(result)).results
  assert.equal(made[0].call, 'sdk.call("com.app/Send", ["contactId", "<contactId>", "chatType", "<chatType>"], "yourHandlerName", "background")')
  assert.equal(made[1].call, 'sdk.call("com.app/Open", [], "yourHandlerName", "foreground")')
})
check('nested once more, it is filled at the same depth', () => {
  const made = JSON.parse(JSON.parse(H.withCallArguments(JSON.stringify({find_intent_function: result}))).find_intent_function).results
  assert.equal(made[0].call, 'sdk.call("com.app/Send", ["contactId", "<contactId>", "chatType", "<chatType>"], "yourHandlerName", "background")')
})
check('a parameter called description does not hide the required ones', () => {
  const event = JSON.stringify({results: [{kind: 'celia', description: 'Adds an event, parameters -- title: string -- t (required); description: string -- d; dtStart: int -- s (required)',
    call: 'sdk.call("cal/Create", [], "yourHandlerName", "background")'}]})
  const filled = 'sdk.call("cal/Create", ["title", "<title>", "dtStart", "<dtStart>"], "yourHandlerName", "background")'
  assert.equal(JSON.parse(H.withCallArguments(event)).results[0].call, filled)
  const nested = JSON.stringify({find_intent_function: event})
  assert.equal(JSON.parse(JSON.parse(H.withCallArguments(nested)).find_intent_function).results[0].call, filled)
})
check('a program\'s own calls are left alone', () => {
  const program = 'function f(state: AppState, n: number): AppState {\n  sdk.call("com.app/Send", [], "done", "background");\n  return state;\n}\n'
  assert.equal(H.withCallArguments(program), program)
})
check('filled twice, it is filled once', () => assert.equal(H.withCallArguments(H.withCallArguments(result)), H.withCallArguments(result)))
check('messages without a hint come back as they are', () => {
  const messages = [{role: 'system', content: 'x'}, {role: 'user', content: 'y'}]
  assert.equal(H.withCallHints(messages), messages)
})
console.log('local-call-hints-check: ' + checks + ' ok')
