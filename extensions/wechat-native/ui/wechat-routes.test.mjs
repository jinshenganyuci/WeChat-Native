import assert from 'node:assert/strict'
import { test } from 'node:test'

import { hasWechat, isWechatRoute, patchWechatDraft, replaceWechat, validContact, WECHAT, wechatRecipient, wechatRoutes, withoutWechat } from './wechat-routes.ts'

test('the bare channel is always the administrator, explicit channels retain exact IDs', () => {
  assert.equal(wechatRecipient(WECHAT), '管理员私聊')
  assert.equal(wechatRecipient('WeChat_Native:owner'), '管理员私聊')
  assert.equal(wechatRecipient(WECHAT + ':filehelper'), '文件传输助手')
  assert.equal(wechatRecipient(WECHAT + ':wxid_X'), '好友 · wxid_X')
  assert.equal(wechatRecipient(WECHAT + ':42@chatroom'), '群聊 · 42@chatroom')
  assert.ok(!isWechatRoute('wechat_native_other'))
  assert.ok(!isWechatRoute('weixin'))
})

test('removing or replacing the WeChat route preserves genuine other destinations', () => {
  assert.equal(withoutWechat('wechat_native'), 'local')
  assert.equal(withoutWechat('wechat_native:wxid_X,bot-chat:default,wechat_native:43@chatroom'), 'bot-chat:default')
  assert.equal(withoutWechat('other, wechat_native, another'), 'other,another')
  assert.equal(withoutWechat('other, another'), 'other, another')
  assert.equal(withoutWechat('local'), 'local')
  assert.equal(withoutWechat('feishu:ID, WeChat_Native:wxid_X, weixin, all'), 'feishu:ID,weixin,all')
  assert.ok(hasWechat('feishu:ID, WeChat_Native : wxid_X'))
  assert.ok(!hasWechat('feishu:WeChat_Native, weixin, all'))
})

test('one route per recipient, independent of non-WeChat report destinations', () => {
  const routes = [WECHAT, WECHAT + ':42@chatroom', WECHAT + ':wxid_X', WECHAT + ':filehelper']
  const start = 'feishu:ID, weixin, WeChat_Native:owner, wechat_native, WeChat_Native:42@chatroom'
  assert.deepEqual(wechatRoutes(start), routes.slice(0, 2))
  assert.equal(replaceWechat(start, [...routes, routes[1]]), 'feishu:ID,weixin,' + routes.join(','))
  assert.equal(replaceWechat('local', routes), routes.join(','))
  assert.equal(replaceWechat(start, []), 'feishu:ID,weixin')
  assert.equal(replaceWechat(routes.join(','), []), 'local')
})

test('editing the prompt keeps every destination while changing profile clears only WeChat', () => {
  const deliver = 'telegram,wechat_native:wxid_X,wechat_native:42@chatroom,wechat_native:filehelper'
  const current = { profile: 'default', deliver, prompt: '抓取 TG 更新' }
  const updated = patchWechatDraft(current, { prompt: '按内容决定通知哪些群' })
  assert.equal(updated.deliver, deliver)
  assert.equal(patchWechatDraft(updated, { profile: 'worker' }).deliver, 'telegram')
  assert.equal(patchWechatDraft(updated, { profile: 'worker', deliver: 'wechat_native:wxid_X' }).deliver, 'local')
})

test('a candidate requires a verified friend or room target, never free text or another route', () => {
  const contact = (id, friend = true) => validContact({ target: { id, type: 'contact' }, is_friend: friend })
  const room = id => validContact({ target: { id, type: 'room' } })
  assert.ok(contact('wxid_X'))
  assert.ok(room('42@chatroom'))
  assert.ok(!contact('wxid_X', false))
  for (const value of ['', '42@chatroom', 'owner', 'filehelper', 'gh_id', '人名', 'wxid_a,other', 'wxid_a:thread', '\u202etarget', 'x\n']) {
    assert.ok(!contact(value))
  }
  for (const value of ['wxid_user', 'wxid_a@chatroom:thread', 'a,other@chatroom', 'a@chatroom\r']) {
    assert.ok(!room(value))
  }
})
