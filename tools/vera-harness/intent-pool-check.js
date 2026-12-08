// The pool find_intent_function searches (VeraIntentIndex.allEntries): the hand-checked catalogue first, then celia's
// entries the phone has, then the rest of the registry. A row's fixed parameters are written into its call; an intent
// known to answer "ok" and ignore what it was sent (tier 'ignored') and an app that does nothing it is asked
// (unreachableTarget) are never offered, from any tier.
'use strict'
const assert = require('node:assert/strict')
const {loadVera} = require('./source-loader')
const reg = loadVera('VeraIntentRegistry')
const celia = loadVera('VeraCeliaIntentIndex')
const catalog = loadVera('VeraIntentCatalog')

function entry(bundle, intentName, modes) {
  const e = new reg.RegistryEntry()
  Object.assign(e, {target: bundle + '/entry/EntryAbility/' + intentName, bundle, intentName, modes})
  return e
}
reg.registryEntries = () => [
  entry('com.huawei.hmos.notepad', 'CreateNote', 'foreground'),
  entry('com.huawei.hmos.maps.app', 'StartNavigate', 'foreground'),
  entry('com.huawei.hmos.maps.app', 'ViewSearchPageLocal', 'foreground'),
  entry('com.huawei.hmos.clock', 'CreateTimer', 'background')
]
const navigate = new celia.CeliaIntentEntry()
Object.assign(navigate, {bundle: 'com.huawei.hmos.maps.app', intentName: 'StartNavigate', name: 'navigate',
  description: 'starts navigation'})
const search = new celia.CeliaIntentEntry()
Object.assign(search, {bundle: 'com.huawei.hmos.maps.app', intentName: 'ViewSearchPageLocal', name: 'map_search',
  description: 'searches the map'})
celia.celiaIntentIndexEntries = () => [navigate, search]
// A row from the phone's own file (VeraCatalogFile), with the constant that makes it specific.
catalog.INTENT_CATALOG.push(new catalog.IntentSpec('setBluetooth', 'com.huawei.hmos.settings', 'phone_settings',
  'DefaultIntentBackgroundUiAbility', 'SetSettingSwitch',
  [new catalog.IntentParam('on', 'string', 'switchFlag', ['0', '1'])], 'turns Bluetooth on or off', 'probed',
  'background', 'intent', new Map([['itemName', 'bluetooth']])))

assert.equal(catalog.ignoredIntent('com.huawei.hmos.maps.app', 'ViewSearchPageLocal'), true)
assert.equal(catalog.ignoredIntent('com.huawei.hmsapp.music', 'ViewSearchPageLocal'), false)
assert.equal(catalog.unreachableTarget('com.huawei.hmos.clock/entry/EntryAbility/CreateTimer'), true)
assert.equal(catalog.unreachableTarget('com.huawei.hmos.notepad'), false)

const pool = loadVera('VeraIntentIndex').allEntries()
const kinds = pool.map(e => e.kind + ' ' + e.name)
assert.deepEqual(kinds, [
  'catalog playMusicList', 'catalog startNavigate', 'catalog navigateTo', 'catalog openMusicPage',
  'catalog openCalendar', 'catalog searchInMusic', 'catalog setBluetooth',
  'celia com.huawei.hmos.maps.app/entry/EntryAbility/StartNavigate',
  'raw com.huawei.hmos.notepad/entry/EntryAbility/CreateNote'
], kinds.join('\n'))
const byName = name => pool.find(e => e.name === name)
// The probed destination keys, which celia's own schema spells dstLoaction.
assert.match(byName('navigateTo').description, /dstLocation\.locationName \(string\), dstLocation\.latitude/)
assert.equal(byName('openCalendar').callHint, 'sdk.call("com.huawei.hmos.calendar/phone/MainAbility", [], "yourHandlerName")')
assert.equal(byName('startNavigate').callHint, 'sdk.call("com.huawei.hmos.maps.app/entry/EntryAbility/StartNavigate", ' +
  '["dstLocationType", "家", "trafficType", "Drive"], "yourHandlerName", "foreground")')
assert.equal(byName('setBluetooth').callHint, 'sdk.call("com.huawei.hmos.settings/phone_settings/' +
  'DefaultIntentBackgroundUiAbility/SetSettingSwitch", ["itemName", "bluetooth", "switchFlag", "0"], "yourHandlerName", "background")')

console.log('intent-pool-check: ok')
