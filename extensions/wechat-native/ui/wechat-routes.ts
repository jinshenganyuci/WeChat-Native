/** Only stable identifiers from a directory response can become explicit cron routes. */
export const WECHAT = 'wechat_native'

export type Contact = {
  target: { type: 'contact' | 'room'; id: string }
  is_friend?: boolean
  nickname?: string
  remark?: string
}

export function isWechatRoute(id: string) {
  return id.split(':', 1)[0].trim().toLowerCase() === WECHAT
}

export function hasWechat(deliver: string) {
  return deliver.split(',').some(isWechatRoute)
}

function external(id: string) {
  if (!isWechatRoute(id)) return false
  const target = recipientId(id)
  return Boolean(target && target !== 'owner' && target !== 'filehelper')
}

/** Preserve the original value when no WeChat route is removed. */
export function withoutWechat(deliver: string, externalOnly = false): string {
  const remove = externalOnly ? external : isWechatRoute
  const parts = deliver.split(',')
  if (!parts.some(remove)) return deliver
  return parts.map(item => item.trim()).filter(item => item && !remove(item)).join(',') || 'local'
}

export function validContact(item: Contact) {
  const target = item?.target
  if (!target || typeof target.id !== 'string') return false
  if (target.type === 'room') return /^[A-Za-z0-9_-]{1,128}@chatroom$/.test(target.id)
  return target.type === 'contact' && item.is_friend === true && /^[A-Za-z0-9_-]{1,128}$/.test(target.id)
    && !/^(?:gh_|(?:all|owner|filehelper|weixin|fmessage|newsapp|notification_messages|brandsessionholder|medianote|floatbottle|weibo|qqmail|weixinreminder|message_fold)$)/i.test(target.id)
}

function recipientId(id: string) {
  const separator = id.indexOf(':')
  return separator < 0 ? '' : id.slice(separator + 1).trim()
}

export function wechatRecipient(id: string) {
  const raw = recipientId(id)
  if (!raw || raw === 'owner') return '管理员私聊'
  if (raw === 'filehelper') return '文件传输助手'
  return (raw.endsWith('@chatroom') ? '群聊 · ' : '好友 · ') + raw
}
