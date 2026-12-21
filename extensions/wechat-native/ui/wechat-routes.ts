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

/** Profile changes clear every WeChat route. The prompt never determines an address. */
export function patchWechatDraft<T extends { profile: string; deliver: string }>(current: T, patch: Partial<T>): T {
  const next = { ...current, ...patch }
  if (next.profile !== current.profile) next.deliver = withoutWechat(next.deliver)
  return next
}

export function withoutWechat(deliver: string): string {
  if (!hasWechat(deliver)) return deliver
  return deliver.split(',').map(item => item.trim()).filter(item => item && !isWechatRoute(item)).join(',') || 'local'
}

/** Only the channel name is case insensitive. IDs retain their exact spelling. */
export function wechatRoutes(deliver: string): string[] {
  return [...new Set(deliver.split(',').filter(isWechatRoute).map(recipientId)
    .map(id => id && id !== 'owner' ? WECHAT + ':' + id : WECHAT))]
}

export function replaceWechat(deliver: string, routes: string[]): string {
  const others = withoutWechat(deliver).split(',').map(item => item.trim()).filter(item => item && item !== 'local')
  return [...others, ...new Set(routes)].join(',') || 'local'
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
