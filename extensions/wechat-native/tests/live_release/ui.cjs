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
  const expected = step === 'upgrade' ? '0.15.0' : '0.15.1'
  await until(async () => {
    try {
      const status = await (await request.get(url + '/api/status', {timeout: 4000})).json()
      if (!status.gateway_running || status.version !== '1.0.8') return false
      const result = await request.post(url + '/auth/password-login', {headers,
        data: {provider: 'basic', username: 'fixture', password: read('tmp/login').trim()}})
      if (!result.ok()) return false
      const state = await api('updates/status')
      return state.builtin === '0.15.0' && state.running === expected && state.current === expected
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
    assert(permissions.ready && permissions.mcp.some(m => m.name === 'alist_guest' && m.approved))
    await send('REBOOT', 'alice')
    await send('FR_REBOOT', 'wx_friend', 'dm')
    await send('FILE_REBOOT', 'bob')
    await until(() => read('logs/peer.log').split('UPLOAD VERIFIED').length === 3, 'upload after restart')
    await api('rooms/revoke', ref)
    await until(() => !JSON.parse(read('tmp/people')).rooms.includes(group.room), 'phone retained grant')
    await send('UNAUTHORIZED', 'bob', 'at', false)
    await until(() => JSON.parse(read('tmp/ack')).after === read('tmp/events').trim().split('\n').length, 'ACK')
    const result = await api('rooms/bind', {...ref, model: ''})
    assert.equal(result.profile, group.profile)
    await send('INVALID', 'bob', 'userquote', false)
    await send('UNLISTED', 'stranger', 'dm', false)
    await send('REGRANTED', 'alice')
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
    await mutation('updates/rollback', '回滚到 v0.15.0')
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
  await p.getByLabel('搜索微信好友').fill('wx_friend')
  await click('搜索')
  await click('授权')
  const friend = await mutation('bind', '确认授权')
  assert(friend.profile.startsWith('wx-'))
  await send('FRIEND', 'wx_friend', 'dm')
  await send('BOB', 'bob')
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
  await go(/^隔离报账群$/)
  await click('AI 模型')
  await click('lab-tiny')
  await p.keyboard.press('Escape')
  await wait(650)
  await click('动作')
  await p.getByRole('switch', {name: 'Vision / Image Analysis'}).click()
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
  await click('添加资源服务')
  await p.locator('select:visible').first().selectOption('alist_guest')
  await p.locator('input[type=url]:visible').fill('http://10.233.115.1:5279')
  await mutation('rooms/configure', '保存配置')
  await text('待放行').waitFor()
  await send('PENDING', 'bob')
  await click('放行')
  await mutation('rooms/mcp', '确认放行')
  await send('AUDIT_OWNER', 'owner')
  await send('FILE_A', 'alice')
  await until(() => read('logs/peer.log').includes('UPLOAD VERIFIED'), 'file receipt')
  await send('MODEL_SWITCH', 'owner', 'dm')
  await p.keyboard.press('Escape')
  await wait(700)
  await go(/^对话$/)
  await text('隔离报账群').waitFor()
  await text('测试备注').waitFor()
  await p.screenshot({path: 'logs/sidebar.png'})
}
;(async () => {
  const browser = await chromium.launch({headless: true, executablePath: '/usr/bin/chromium',
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-background-networking', '--disable-sync']})
  try { await test(browser) } finally { await browser.close() }
})().catch(err => {console.error(err.message.slice(0, 720)); process.exitCode = 1})
