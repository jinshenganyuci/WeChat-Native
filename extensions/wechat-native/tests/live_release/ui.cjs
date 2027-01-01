// Real Chromium in the isolated container network namespace. No gateway patches.
const { chromium } = require('playwright-core')
const fs = require('node:fs')
const assert = require('node:assert/strict')
const {execFileSync} = require('node:child_process')
const path = require('node:path')
const url = 'http://127.0.0.1:9120'
const step = process.argv[2]
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const read = file => fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : ''
async function until(test, message, timeout = 150000) {
  const start = Date.now()
  while (Date.now() - start < timeout) {
    if (await test()) return
    await sleep(1000)
  }
  throw Error(message)
}
async function send(tag, sender, mode = 'at', reply = true) {
  execFileSync('python3', ['-B', path.join(__dirname, 'evt.py'), tag, sender, mode], {stdio: 'inherit'})
  if (tag.startsWith('/') || tag.startsWith('CAP_')) {
    const id = JSON.parse(read('tmp/events').trim().split('\n').at(-1)).event_id
    const action = () => read('logs/sends').trim().split('\n').filter(Boolean).map(line => JSON.parse(line))
      .find(a => a.reply_to_event_id === id && !/^(⏳|💭|📥|📤)/u.test(a.content.text))
    await until(action, tag)
    const text = action().content.text
    if (tag.startsWith('/群撤销')) assert(text.includes('已删除该群专属档案'), text)
    else if (tag.startsWith('/')) assert(text.includes('已为你开启新会话'), text)
    else assert(!/DSML|run_command|\/opt\/|config\.yaml/.test(text) &&
      text.includes(tag === 'CAP_ON' ? 'alist_guest' : '没有放行'), text)
    return
  }
  if (reply) await until(() => read('logs/sends').includes('OK LAB_' + tag), tag)
}
async function test(browser) {
  const context = await browser.newContext({locale: 'zh-CN', viewport: {width: 1536, height: 980}})
  const request = context.request
  const headers = {Origin: url, Referer: url + '/login', 'X-Requested-With': 'XMLHttpRequest', 'Sec-Fetch-Site': 'same-origin'}
  async function api(endpoint, data) {
    const response = await request.fetch(url + '/api/plugins/wechat_native/' + endpoint + '?profile=default',
      {headers, method: data ? 'POST' : 'GET', data})
    assert.equal(response.status(), 200, endpoint)
    return response.json()
  }
  const builtin = process.env.WN_TEST_UPGRADE ? '0.18.0' : '0.18.2'
  const expected = step === 'upgrade' ? builtin : (process.env.WN_TEST_UPGRADE || builtin)
  const publicServices = ['alist_guest', 'shiyun_uc', 'shiyun_quark', 'tg_channels', 'video2gif']
  await until(async () => {
    try {
      const status = await (await request.get(url + '/api/status', {timeout: 4000})).json()
      if (!status.gateway_running || status.version !== '1.1.2') return false
      const result = await request.post(url + '/auth/password-login', {headers,
        data: {provider: 'basic', username: 'fixture', password: read('tmp/login').trim()}})
      if (!result.ok()) return false
      const state = await api('updates/status')
      return state.builtin === builtin && state.running === expected && state.current === expected
    } catch { return false }
  }, step + ' gateway not ready', 240000)
  console.log('RUNNING', expected, step)
  const p = await context.newPage()
  p.setDefaultTimeout(30000)
  const wait = ms => p.waitForTimeout(ms)
  const text = label => p.getByText(label, {exact: true}).filter({visible: true}).first()
  const click = async label => {await text(label).click(); await wait(850)}
  const go = async name => {await p.getByRole('button', {name}).first().click(); await wait(850)}
  async function mutation(suffix, label) {
    const request = p.waitForResponse(r => r.url().includes('/wechat_native/' + suffix)
      && r.request().method() === 'POST')
    const start = Date.now()
    await text(label).click()
    const result = await request
    const elapsed = Date.now() - start
    console.log(suffix, result.status(), elapsed, 'ms')
    assert.equal(result.status(), 200)
    if (suffix.endsWith('bind')) assert(elapsed < 10000)
    return result.json()
  }
  async function panel() {
    await p.keyboard.press('Escape')
    await wait(500)
    await go(/^连接$/)
    await click('消息平台')
    await click('WeChat Native')
    await text('检查更新').waitFor()
  }
  if (step === 'verify') {
    const state = await api('state')
    const group = state.rooms.find(r => r.room === '101@chatroom')
    assert(group && state.online && !state.sync_pending && state.admin === 'owner')
    const ref = {room_scope: state.room_scope, room: group.room, profile: group.profile}
    const permissions = await api('rooms/permissions', ref)
    assert(permissions.ready && publicServices.every(name =>
      permissions.mcp.some(m => m.name === name && m.approved && m.imported)))
    await send('REBOOT', 'alice')
    await send('FR_REBOOT', 'wx_friend', 'dm')
    await send('FILE_REBOOT', 'bob')
    await until(() => read('logs/peer.log').split('UPLOAD VERIFIED').length === 3, 'upload after restart')
    await p.goto(url, {waitUntil: 'domcontentloaded'})
    await wait(5500)
    await panel()
    await click('撤销群授权')
    await mutation('rooms/revoke', '确认撤销群授权')
    assert(!fs.existsSync('build/lab/data/profiles/' + group.profile))
    const retired = await api('state')
    assert(!retired.profiles.includes(group.profile) && !retired.reserved[group.profile])
    await until(() => !JSON.parse(read('tmp/people')).rooms.includes(group.room), 'phone retained grant')
    await send('UNAUTHORIZED', 'bob', 'at', false)
    await until(() => JSON.parse(read('tmp/ack')).after === read('tmp/events').trim().split('\n').length, 'ACK')
    const result = await api('rooms/bind', {...ref, profile: '', model: ''})
    assert.notEqual(result.profile, group.profile)
    assert.deepEqual((await api('rooms/permissions', {...ref, profile: result.profile})).mcp, [])
    await send('INVALID', 'bob', 'userquote', false)
    await send('UNLISTED', 'stranger', 'dm', false)
    await send('REGRANTED', 'alice')
    await send('/群撤销 101@chatroom', 'owner', 'dm')
    assert(!fs.existsSync('build/lab/data/profiles/' + result.profile))
    assert((await api('state')).bindings[0].profile === state.bindings[0].profile)
    return
  }
  await p.goto(url, {waitUntil: 'domcontentloaded'})
  await wait(5600)
  await panel()
  if (step === 'upgrade') {
    await mutation('updates/check', '检查更新')
    await text('升级微信插件').waitFor()
    await mutation('updates/install', '升级微信插件')
    return
  }
  if (step === 'rollback') {
    await mutation('updates/rollback', '回滚到 v' + builtin)
    return
  }
  assert.equal(step, 'create')
  await api('owner', {wxid: 'owner'})
  await p.getByRole('button', {name: '刷新授权列表'}).click()
  await text('浏览群聊').waitFor()
  await click('浏览群聊')
  await click('授权此群')
  const group = await mutation('rooms/bind', '开启群智能体')
  assert(group.profile.startsWith('group-'))
  await send('FIRST', 'alice')
  await send('CAP_OFF', 'alice')
  await p.getByLabel('搜索微信好友').fill('wx_friend')
  await click('搜索')
  await click('授权')
  const friend = await mutation('bind', '确认授权')
  assert(friend.profile.startsWith('wx-'))
  await send('FRIEND', 'wx_friend', 'dm')
  await send('/reset', 'wx_friend', 'dm')
  await send('FR_NEW', 'wx_friend', 'dm')
  await send('BOB', 'bob')
  await send('/new', 'alice')
  await send('NEW', 'alice')
  await send('OWNER', 'owner', 'ownerquote')
  await send('QUOTE', 'bob', 'quote')
  await send('QFILE', 'alice', 'qfile')
  await send('MAIN', 'owner', 'dm')
  await p.keyboard.press('Escape')
  await wait(500)
  await go(/^智能体$/)
  await text('测试备注').waitFor()
  await go(/^隔离报账群/)
  await click('指令')
  await p.locator('[contenteditable=true]:visible').first().click()
  await p.keyboard.press('Control+End')
  await p.keyboard.insertText(' SOUL_TEST')
  await go('保存 SOUL.md')
  await until(() => read('build/lab/data/profiles/' + group.profile + '/SOUL.md').includes('SOUL_TEST'),
    'SOUL save did not persist')
  await wait(2000)
  await go(/^隔离报账群$/)
  await click('AI 模型')
  await click('lab-tiny')
  await p.keyboard.press('Escape')
  await wait(650)
  await click('动作')
  const vision = p.getByRole('switch', {name: 'Vision / Image Analysis'})
  assert.equal(await vision.getAttribute('aria-checked'), 'true')
  await vision.click()
  await wait(1800)
  if (process.env.WN_PUBLIC_FIXTURE) await send('DISABLED', 'alice')
  await vision.click()
  await wait(1600)
  await go(/^隔离报账群$/)
  await click('语音')
  for (const name of ['Voice Chat（非实时）', '自动：就绪时实时']) {
    await p.getByRole('combobox').first().click()
    await p.getByRole('option', {name}).click()
    await wait(1600)
  }
  await send('AFTER_SETTINGS', 'alice')
  await panel()
  await click('群资源服务')
  await p.getByRole('button', {name: '绑定并放行 alist_guest'}).waitFor()
  assert.equal(await p.locator('input[type=url]:visible').count(), 0)
  const labels = await p.getByRole('button', {name: /^绑定并放行 /}).allTextContents()
  assert.equal(labels.length, publicServices.length)
  for (const name of publicServices) {
    assert.equal(await p.getByRole('button', {name: '绑定并放行 ' + name, exact: true}).count(), 1)
  }
  await p.screenshot({path: 'logs/resources.png'})
  await send('PENDING', 'bob')
  for (const name of publicServices) {
    const response = p.waitForResponse(r => r.url().includes('/wechat_native/rooms/link?'))
    await go('绑定并放行 ' + name)
    const result = await response
    assert.equal(result.status(), 200)
    const view = await result.json()
    assert(view.mcp.some(s => s.name === name && s.approved && s.imported))
    assert(!/Bearer |ALIST_TOKEN|_TOKEN|authorization|alist_mcp|tg-ca.crt/i.test(JSON.stringify(view)))
    assert.deepEqual(Object.keys(result.request().postDataJSON()).sort(),
      ['fingerprint', 'profile', 'room', 'room_scope', 'server'])
    console.log('LINKED', name)
  }
  await send('CAP_ON', 'alice')
  if (process.env.WN_PUBLIC_FIXTURE) {
    await send('PUBLIC_SEARCH', 'alice')
    await send('PUBLIC_PAGE', 'alice')
    await send('PUBLIC_DRAW', 'alice')
    await send('PUBLIC_VISION', 'bob', 'qimage')
  }
  await send('AUDIT_OWNER', 'owner')
  await send('FILE_A', 'alice')
  await until(() => read('logs/peer.log').includes('UPLOAD VERIFIED'), 'file receipt')
  for (const tag of ['TG', 'QUARK', 'UC', 'GIF']) {
    await send('RESOURCE_' + tag, 'alice')
    assert(read('logs/peer.log').includes('RESOURCE VERIFIED ' + tag), tag)
  }
  await send('MODEL_SWITCH', 'owner', 'dm')
  assert(read('logs/peer.log').includes('TOOL {"state": "updated", "room": "101@chatroom"'), 'missing owner model receipt')
  assert.equal((await api('state')).rooms[0].model, 'lab-economy')
  await p.keyboard.press('Escape')
  await wait(700)
  await go(/^对话$/)
  await text('隔离报账群').waitFor()
  await text('测试备注').waitFor()
  await p.screenshot({path: 'logs/sidebar.png'})
  const control = await request.post(url + '/api/profiles', {headers, timeout: 300000,
    data: {name: 'ordinary', soul: 'UNBOUND_SENTINEL', no_skills: true}})
  assert.equal(control.status(), 200)
  assert((await control.json()).ok)
}
;(async () => {
  const browser = await chromium.launch({headless: true, executablePath: '/usr/bin/chromium',
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-background-networking', '--disable-sync']})
  try { await test(browser) } catch (e) {
    const page = browser.contexts()[0]?.pages()[0]
    if (page) await page.screenshot({path: 'logs/failure.png'}).catch(() => {})
    throw e
  } finally { await browser.close() }
})().catch(err => {console.error(err.message.slice(0, 720)); process.exitCode = 1})
