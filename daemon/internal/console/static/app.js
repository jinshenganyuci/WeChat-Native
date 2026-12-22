'use strict'

// The session cookie is HttpOnly. Keep its anti-CSRF proof, directory and actions in memory only.
const $ = id => document.getElementById(id)
const all = selector => document.querySelectorAll(selector)
const compact = matchMedia('(max-width: 760px)')
const systemTheme = matchMedia('(prefers-color-scheme: dark)')
const pages = { overview: '总览', contacts: '通讯录', tasks: '任务', settings: '设置' }
const media = { text: '文字', image: '图片', native_gif: 'GIF 动图', file: '文件', voice: '语音', video: '视频', quote: '引用', contacts: '通讯录', room_members: '群成员', mention: '群内提及', room_mention: '群内提及', room_mention_batch: '群内多人提及', room_mention_cron: '定时群内提及', owner_dm_direct: '管理员私聊直发', owner_room_direct: '管理员群聊直发', favorites_owner: '管理员微信收藏' }
const groups = {
  pending: ['待发送', 'info', 'pending'], unknown: ['待确认', 'warn', 'question'],
  sent: ['已确认', 'good', 'ok'], failed: ['失败', 'bad', 'error']
}
const stages = {
  queued: ['排队中', 'info'], preparing: ['准备中', 'info'], submitting: ['提交中', 'info'],
  unknown: groups.unknown, sent: groups.sent, failed: groups.failed,
  expired: ['已过期', 'neutral'], cancelled: ['已取消', 'neutral']
}
const reasons = {
  pending_evidence: '微信尚未给出明确回执。', native_id_missing: '未取得微信消息编号，暂时无法补查。',
  pre_submit_failed: '准备发送时失败，内容未交给微信发送。',
  receipt_timeout: '等待回执超时，仍有可能发送成功。', daemon_restart: '服务重启，需核对原始回执。',
  binding_changed: '微信账号发生变化，原任务已停止。', deadline: '超出发送时限。',
  dependency_failed: '前置任务未完成。', target_denied: '目标已不在授权范围内。',
  not_a_friend: '收件人已不在微信好友中。', room_member_changed: '群成员或显示名已变化，请重新核对。',
  directory_unavailable: '手机暂时无法核实好友或群成员。',
  cancelled_by_client: '客户端已取消此任务。', other: '请导出诊断报告进一步排查。'
}
const errors = {
  invalid_code: '配对码有误或已失效，请使用新的配对码。', session_expired: '配对已失效，请重新配对。',
  forbidden: '当前会话无权执行此操作，请刷新后再试。', feature_disabled: '此操作已关闭，请在设置中开启。',
  invalid_request: '请检查输入的内容。', not_found: '找不到这项记录，请刷新列表。',
  not_reconcilable: '当前任务暂时无法补查，请查看最新状态。', idempotency_conflict: '测试标识有冲突，请查看原任务。',
  cursor_expired: '目录已更新，请重新搜索。', rate_limited: '操作频繁，请稍后再试。',
  identity_unverified: '尚未核实微信账号，请检查分身登录状态。', wechat_not_ready: '微信尚未响应，请检查分身是否在线。',
  service_not_ready: '手机服务正在恢复，请稍后再试。', offline: '无法连接手机，请检查局域网和证书。',
  unknown: '操作未完成，请刷新后检查。'
}
let session, statusData, settings, testKey, themeChoice
let view = 'overview', offline = false, refreshing = false, changing = false
let timer, toastTimer, revision = 0, taskRevision = 0, directoryRevision = 0
let tasks = [], task, filter = 'all', offset = 0, hasMore = false
let contacts = [], contact, query = '', cursor, memberCursor
const stale = Symbol('cancelled')

function tag(type, classes, value) {
  const el = document.createElement(type)
  if (classes) el.className = classes
  if (value != null) el.textContent = value
  return el
}
function icon(type) {
  const ns = 'http://www.w3.org/2000/svg'
  const el = document.createElementNS(ns, 'svg')
  el.setAttribute('class', 'icon')
  el.setAttribute('aria-hidden', 'true')
  const use = document.createElementNS(ns, 'use')
  use.setAttribute('href', '#i-' + type)
  el.append(use)
  return el
}
function tile(type, tone = 'neutral') {
  const el = tag('span', 'tile ' + tone)
  el.append(icon(type))
  return el
}
function button(label, cls, click, symbol) {
  const el = tag('button', cls, label)
  el.type = 'button'
  if (symbol) el.prepend(icon(symbol))
  el.addEventListener('click', click)
  return el
}
function pill(label, tone) { return tag('span', 'pill ' + tone, label) }
function facts(rows) {
  const dl = tag('dl')
  for (const [label, value] of rows) {
    const line = tag('div', 'kv'), info = tag('dd')
    info.append(value ?? '—')
    line.append(tag('dt', '', label), info)
    dl.append(line)
  }
  return dl
}
function placeholder(symbol, title, hint = '') {
  const el = tag('div', 'empty')
  el.append(tile(symbol), tag('strong', '', title))
  if (hint) el.append(tag('span', '', hint))
  return el
}
function dateTime(value, full = false) {
  const d = new Date(value || '')
  if (!Number.isFinite(d.getTime()) || d.getFullYear() < 2000) return '暂无记录'
  const pad = num => String(num).padStart(2, '0')
  const day = d.toDateString() === new Date().toDateString() ? '' : (d.getMonth()+1) + '月' + d.getDate() + '日 '
  return day + pad(d.getHours()) + ':' + pad(d.getMinutes()) + (full ? ':' + pad(d.getSeconds()) : '')
}
function size(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return '—'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let i = 0
  while (bytes >= 1024 && i < units.length - 1) { bytes /= 1024; i++ }
  return Number(bytes.toFixed(1)) + ' ' + units[i]
}
function flash(message) {
  clearTimeout(toastTimer)
  $('toast').textContent = message
  $('toast').hidden = false
  toastTimer = setTimeout(() => { $('toast').hidden = true }, 3600)
}
function applyTheme() {
  const dark = themeChoice ?? systemTheme.matches
  document.documentElement.dataset.theme = dark ? 'dark' : 'light'
  $('theme').replaceChildren(icon(dark ? 'sun' : 'moon'))
  $('theme').title = dark ? '切换浅色模式' : '切换深色模式'
  $('theme').setAttribute('aria-label', $('theme').title)
}
$('theme').onclick = () => { themeChoice = document.documentElement.dataset.theme !== 'dark'; applyTheme() }
systemTheme.addEventListener('change', applyTheme)
applyTheme()

async function api(path, body) {
  const active = session
  const ac = new AbortController()
  const timeout = setTimeout(() => ac.abort(), path === 'status' ? 8000 : 24000)
  const headers = { Accept: 'application/json' }
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
    if (active) headers['X-CSRF-Token'] = active.csrf
  }
  let response, result
  try {
    response = await fetch('/api/' + path, { method:body === undefined ? 'GET' : 'POST',
      headers, credentials:'same-origin', cache:'no-store', redirect:'error', signal:ac.signal, body:JSON.stringify(body) })
    if (response.ok && path === 'export') result = await response.blob()
    else if (response.status !== 204) result = await response.json().catch(() => null)
  } catch {
    if (active !== session) throw stale
    if (active) disconnected()
    throw new Error(errors.offline)
  } finally { clearTimeout(timeout) }
  if (active !== session) throw stale
  if (response.status === 401 && active) { lock(errors.session_expired); throw stale }
  if (!response.ok || (!result && response.status !== 204)) {
    const code = result?.code
    throw new Error(Object.hasOwn(errors, code) ? errors[code] : errors.unknown)
  }
  return result
}
function lock(note = '') {
  session = statusData = settings = testKey = task = contact = cursor = memberCursor = undefined
  tasks = []; contacts = []; query = ''; filter = 'all'; offset = 0; hasMore = false
  revision++; taskRevision++; directoryRevision++
  clearTimeout(timer)
  $('modal').close()
  $('app').hidden = $('boot').hidden = $('toast').hidden = true
  $('login').hidden = false
  $('login-error').textContent = note
  $('show-code').setAttribute('aria-pressed', 'false')
  $('show-code').setAttribute('aria-label', '显示配对码')
  $('show-code').replaceChildren(icon('show'))
  $('pair-code').type = 'password'
  $('login-form').reset(); $('search-form').reset(); $('preferences').reset()
  for (const name of ['recent','stats','connection','contact-list','contact-detail','task-list','task-detail',
    'clients','capabilities','storage','device','dialog-body','dialog-actions','attention','title','updated',
    'contact-count','task-count','save-note','session-until','offline-note','service-label','next-step','cap-count']) {
    $(name).replaceChildren()
  }
  $('headline').textContent = '正在获取状态'
  $('offline').hidden = $('attention').hidden = $('more-contacts').hidden = $('pager').hidden = true
  $('view-tasks').classList.remove('selected'); $('view-contacts').classList.remove('selected')
  $('hero').dataset.condition = 'down'
  $('search-submit').disabled = $('allow-test').disabled = $('allow-reconcile').disabled = true
  document.title = '连接手机 · WeChat Native'
  offline = refreshing = changing = false
}
function start(data) {
  if (!data?.csrf) { lock(errors.session_expired); return }
  session = data
  $('session-until').textContent = dateTime(data.expires_at) + ' 到期'
  $('boot').hidden = $('login').hidden = true
  $('app').hidden = false
  $('contact-list').replaceChildren(placeholder('book', '查找好友或群聊', '输入备注、昵称或完整微信 ID。'))
  $('contact-detail').replaceChildren(placeholder('person', '选择一位联系人', '可以复制 wxid 或查询群成员。'))
  $('task-detail').replaceChildren(placeholder('tasks', '选择任务查看回执'))
  navigate(currentPage(), false)
  refresh(false)
}
$('show-code').onclick = () => {
  const show = $('pair-code').type === 'password'
  $('pair-code').type = show ? 'text' : 'password'
  $('show-code').setAttribute('aria-pressed', String(show))
  $('show-code').setAttribute('aria-label', show ? '隐藏配对码' : '显示配对码')
  $('show-code').replaceChildren(icon(show ? 'hide' : 'show'))
}
$('login-form').onsubmit = async event => {
  event.preventDefault()
  if ($('login-submit').disabled) return
  const code = $('pair-code').value.trim().toLowerCase()
  if (!/^[0-9a-f]{32}$/.test(code)) { $('login-error').textContent = '请输入 32 位配对码，仅含数字和字母 a 至 f。'; return }
  $('login-submit').disabled = true
  $('pair-code').value = ''
  $('login-error').textContent = ''
  try { start(await api('login', {code})) }
  catch (e) { if (e !== stale) lock(e.message) }
  finally { $('login-submit').disabled = false }
}
function currentPage() {
  const hash = location.hash.slice(1)
  return Object.hasOwn(pages, hash) ? hash : 'overview'
}
function navigate(page, push = true, openID) {
  if (!session) return
  if (push && (page !== view || currentPage() !== page)) history.pushState(null, '', '#' + page)
  view = page
  revision++
  document.title = pages[view] + ' · WeChat Native'
  $('title').textContent = pages[view]
  for (const nav of all('[data-nav]')) {
    if (nav.dataset.nav === view) nav.setAttribute('aria-current', 'page')
    else nav.removeAttribute('aria-current')
  }
  for (const key of Object.keys(pages)) $('view-' + key).hidden = view !== key
  for (const split of all('.split')) split.classList.remove('selected')
  window.scrollTo(0, 0)
  if (view === 'tasks' && !offline) loadTasks(openID)
  if (view === 'settings' && !offline) loadSettings()
  if (view === 'contacts' && contact && !compact.matches) showContact(contact, false)
}
for (const nav of all('[data-nav]')) nav.onclick = () => navigate(nav.dataset.nav)
window.addEventListener('popstate', () => navigate(currentPage(), false))
document.querySelector('.skip').onclick = event => { event.preventDefault(); $('content').focus() }
function followDetail(page) {
  if (!compact.matches) return
  if (!history.state?.detail) history.pushState({detail:true}, '', '#' + page)
  $('view-' + page).classList.add('selected')
  window.scrollTo(0, 0)
}
function backButton(page) {
  const btn = button('返回' + pages[page], 'link back', () => {
    if (history.state?.detail) history.back()
    else $('view-' + page).classList.remove('selected')
  }, 'back')
  return btn
}
function disconnected() {
  offline = true
  $('offline').hidden = false
  $('offline-note').textContent = statusData ? '手机连接中断，显示 ' + dateTime(statusData.checked_at, true) + ' 的记录。' : errors.offline
  $('hero').dataset.condition = 'down'
  $('service-label').textContent = '连接中断'
  $('headline').textContent = '暂时无法确认状态'
  $('next-step').textContent = '请检查手机与浏览器的网络连接。'
  $('updated').textContent = '已离线'
  for (const el of all('[data-remote]')) el.disabled = true
}
function schedule() {
  clearTimeout(timer)
  if (session && !document.hidden) timer = setTimeout(() => refresh(false), 12000)
}
async function refresh(manual) {
  if (!session || refreshing || document.hidden) return
  const active = session, previous = offline
  refreshing = true
  $('refresh').setAttribute('aria-busy','true')
  try {
    const data = await api('status')
    if (!acceptStatus(data)) return
    if (manual || previous) {
      if (view === 'settings') await loadSettings()
      if (view === 'tasks') await loadTasks(task?.id)
      if (view === 'contacts' && query && manual) await searchContacts(false)
    } else if (view === 'tasks' && task && ['queued','preparing','submitting','unknown'].includes(task.state)) {
      await showTask(task.id, false)
    }
  } catch (e) {
    if (e !== stale && active === session) {
      disconnected()
      if (e.message !== errors.offline) $('offline-note').textContent = e.message
    }
  } finally {
    if (session === active) {
      refreshing = false
      $('refresh').removeAttribute('aria-busy')
      schedule()
    }
  }
}
$('refresh').onclick = $('retry').onclick = () => refresh(true)
window.addEventListener('offline', () => { if (session) disconnected() })
window.addEventListener('online', () => { if (session) refresh(true) })
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(timer)
  else if (session) refresh(false)
})
window.addEventListener('pageshow', e => { if (e.persisted && session) refresh(true) })

function acceptStatus(data) {
  if (statusData && (statusData.account !== data.account || statusData.epoch !== data.epoch)) {
    lock('手机账号已变化，请重新配对。'); return false
  }
  if (offline) {
    offline = false
    $('offline').hidden = true
    for (const el of all('[data-remote]')) el.disabled = false
  }
  statusData = data
  const issues = data.issues || [], n = data.counts || {}
  const ready = data.service === 'ready' && data.hook === 'ready' && !!data.account
  $('hero').dataset.condition = !ready ? 'down' : issues.length ? 'warn' : 'ready'
  $('service-label').textContent = data.service === 'ready' ? '手机服务在线' : '服务受限'
  $('headline').textContent = issues[0]?.title || (ready ? '微信已就绪' : '微信未就绪')
  $('next-step').textContent = issues[0]?.hint || (ready ? (n.unknown ? n.unknown + ' 项任务待确认，可在任务详情中查看回执。' :
    '分身已响应，可以正常发送。') : '请检查分身登录状态。')
  $('updated').textContent = '更新于 ' + dateTime(data.checked_at, true)
  $('test-send').disabled = !ready || !data.allow_test || changing
  $('test-send').title = !data.allow_test ? '请先在设置中开启发送测试' : '向文件传输助手发送测试文字'
  $('diagnose').disabled = false
  $('search-submit').disabled = data.hook !== 'ready'
  $('attention').textContent = n.unknown > 99 ? '99+' : n.unknown || ''
  $('attention').hidden = !n.unknown
  if (!$('stats').childElementCount) {
    for (const [key, [label, tone, symbol]] of Object.entries(groups)) {
      const btn = button('', tone, () => goTasks(key))
      btn.dataset.stat = key
      const block = tag('span')
      block.append(tag('small','',label), tag('strong'))
      btn.append(tile(symbol, tone), block)
      $('stats').append(btn)
    }
  }
  for (const btn of all('[data-stat]')) {
    const num = n[btn.dataset.stat] || 0
    btn.querySelector('strong').textContent = num > 99999 ? '99999+' : num.toLocaleString('zh-CN')
    btn.title = groups[btn.dataset.stat][0] + ' ' + num + ' 项'
  }
  const recent = (data.recent || []).slice(0,5)
  if (!$('recent').contains(document.activeElement)) {
    $('recent').replaceChildren(...recent.map(t => taskButton(t, () => goTasks('all', t.id))))
    if (!recent.length) $('recent').append(placeholder('tasks','暂无发送任务','发送后可在这里查看进度。'))
  }
  $('connection').replaceChildren(health(data), facts([
    ['微信最近应答', dateTime(data.last_probe_at,true)], ['客户端最近事件', dateTime(data.last_activity_at,true)],
    ['最近发送确认', dateTime(data.last_sent_at,true)]
  ]))
  return true
}
function health(d) {
  return facts([
    ['手机服务', d.service === 'ready' ? pill('在线','good') : pill('受限','warn')],
    ['微信分身', d.hook === 'ready' ? pill('已响应','good') : pill(d.hook === 'offline' ? '已断开' : '未响应','bad')],
    ['当前账号', d.account || '待核实'], ['息屏保护', d.power_lease === 'registered' ? '已登记' : '未确认']
  ])
}
$('all-tasks').onclick = () => goTasks('all')


function copyButton(value, label = '复制 wxid') {
  const btn = button('', 'icon-btn', async () => {
    try { await navigator.clipboard.writeText(value); flash('已复制') }
    catch {
      const range = document.createRange(), selection = window.getSelection()
      range.selectNodeContents(btn.previousElementSibling)
      selection.removeAllRanges(); selection.addRange(range)
      flash('已选中，请手动复制。')
    }
  }, 'copy')
  btn.setAttribute('aria-label', label); btn.title = label
  btn.dataset.copy = ''
  return btn
}
function codeLine(value, label) {
  const row = tag('div','code')
  row.append(tag('bdi','mono',value),copyButton(value,label))
  return row
}
function taskTitle(item) { return media[item.kind] || '发送任务' }
function recipient(item) { return item.target === 'filehelper' ? '文件传输助手' : item.target || '未标记' }
function taskIcon(item) {
  const glyph = {text:'text',quote:'text',mention:'text',image:'image',native_gif:'native_gif',file:'file',voice:'pulse',video:'monitor'}[item.kind]
  return tile(glyph || 'tasks', {text:'good',image:'info',native_gif:'warn'}[item.kind] || 'neutral')
}
function taskButton(item, click) {
  const btn = button('', 'record', click)
  btn.dataset.task = item.id
  const main = tag('span','main'), right = tag('span','right')
  main.append(tag('span','title',taskTitle(item)),tag('bdi','hint',recipient(item)))
  const [label,tone] = stages[item.state] || groups.unknown
  right.append(pill(label,tone),tag('span','hint',dateTime(item.updated_at)))
  btn.append(taskIcon(item),main,right,icon('next'))
  return btn
}
function goTasks(which, id) {
  filter = which; offset = 0; task = undefined
  navigate('tasks',true,id)
}
for (const btn of all('[data-filter]')) btn.onclick = () => goTasks(btn.dataset.filter)
$('previous').onclick = () => { if (offset >= 20) { offset -= 20; loadTasks() } }
$('next').onclick = () => { if (hasMore) { offset += 20; loadTasks() } }
function taskRows() {
  const list = $('task-list')
  list.replaceChildren(...tasks.map(t => taskButton(t, () => showTask(t.id, true))))
  if (!tasks.length) list.append(placeholder('tasks', '暂无这类任务'))
  for (const btn of list.children) if (btn.dataset.task === task?.id && task) btn.setAttribute('aria-current','true')
}
async function loadTasks(openID) {
  if (offline) return
  const curr = ++taskRevision, screen = revision
  for (const btn of all('[data-filter]')) btn.setAttribute('aria-pressed', String(btn.dataset.filter === filter))
  $('task-count').textContent = '正在读取任务…'
  $('pager').hidden = true
  try {
    const page = await api('tasks?filter=' + filter + '&offset=' + offset)
    if (curr !== taskRevision || screen !== revision) return
    tasks = page.items || []
    hasMore = !!page.has_more
    $('task-count').textContent = tasks.length ? '按最近更新排序 · 本页 ' + tasks.length + ' 项' : ''
    $('pager').hidden = !(hasMore || offset)
    $('previous').disabled = !offset; $('next').disabled = !hasMore
    $('page-number').textContent = '第 ' + (offset / 20 + 1) + ' 页'
    const selected = openID || (!compact.matches && tasks[0]?.id)
    task = undefined
    taskRows()
    if (selected) await showTask(selected, !!openID)
    else $('task-detail').replaceChildren(placeholder('tasks','选择任务查看回执'))
  } catch (e) {
    if (e === stale || curr !== taskRevision || screen !== revision) return
    $('task-count').textContent = ''
    $('task-list').replaceChildren(placeholder('error', '读取失败', e.message))
    $('task-detail').replaceChildren(placeholder('tasks','选择任务查看回执'))
  }
}
async function showTask(id, follow) {
  if (!id) return
  const curr = ++taskRevision, screen = revision, detail = $('task-detail')
  if (follow) followDetail('tasks')
  const local = tasks.find(t => t.id === id)
  if (offline && local) { task = local; renderTask(task); return }
  if (task?.id !== id) detail.replaceChildren(backButton('tasks'),placeholder('pending','正在读取任务…'))
  try {
    const data = await api('tasks/' + encodeURIComponent(id))
    if (curr !== taskRevision || screen !== revision || data.id !== id) return
    const changed = !task || data.state !== task.state || data.updated_at !== task.updated_at || task.id !== id
    task = data
    tasks = tasks.map(t => t.id === data.id ? data : t)
    if (changed) taskRows()
    renderTask(data)
  } catch (e) {
    if (e !== stale && curr === taskRevision && screen === revision) {
      task = undefined
      detail.replaceChildren(backButton('tasks'), placeholder('error','无法显示详情',e.message))
    }
  }
}
function renderTask(item) {
  const panel = $('task-detail'), title = tag('div','detail-title')
  const [label,tone] = stages[item.state] || groups.unknown
  title.append(taskIcon(item),tag('h2','',taskTitle(item)),pill(label,tone))
  const note = item.confirmed ? '微信发送侧已确认。此状态不代表对方已读。' :
    reasons[item.reason] || (item.state === 'unknown' ? '尚无明确回执，请勿重发。' : '')
  panel.replaceChildren(backButton('tasks'), title, codeLine(item.id, '复制任务编号'))
  if (note) panel.append(tag('p','explain',note))
  if (item.state === 'unknown') {
    if (item.can_reconcile && statusData?.allow_reconcile) {
      const btn = button('补查原结果','btn primary',() => reconcile(item,btn),'refresh')
      btn.id = 'reconcile'; btn.dataset.remote = ''; btn.disabled = offline || changing
      panel.append(btn,tag('p','explain','只查询原任务，不会再次发送。'))
    } else panel.append(tag('p','explain',statusData?.allow_reconcile === false ? '已关闭回执补查，可在设置中开启。' : '暂无可补查的回执。'))
  }
  panel.append(tag('h3','','任务信息'),facts([
    ['目标',recipient(item)],['来源',item.client], ['媒体占用',size(item.media_bytes)],
    ['发送许可',item.permitted ? '已签发' : '未签发'],['创建时间',dateTime(item.created_at,true)],
    ['截止时间',dateTime(item.deadline,true)]
  ]))
  const list = tag('ol','timeline')
  const history = item.timeline?.length ? item.timeline : [{state:item.state, at:item.updated_at, reason:item.reason}]
  for (const entry of history) {
    const [name,color] = stages[entry.state] || groups.unknown
    const li = tag('li',color)
    li.append(tag('strong','',name),tag('small','',dateTime(entry.at,true)))
    if (entry.reason) li.append(tag('small','reason',reasons[entry.reason] || reasons.other))
    list.append(li)
  }
  panel.append(tag('h3','','处理记录'),list)
}
async function reconcile(item,btn) {
  if (changing || offline || task?.id !== item.id) return
  changing = btn.disabled = true
  const curr = ++taskRevision, screen = revision
  try {
    const data = await api('tasks/' + encodeURIComponent(item.id) + '/reconcile',{})
    if (curr !== taskRevision || screen !== revision || data.id !== item.id) return
    task = data
    tasks = tasks.map(t => t.id === data.id ? data : t)
    taskRows()
    flash(data.state === 'unknown' ? '微信暂未返回新证据。' : '已取得最新回执。')
  } catch (e) { if (e !== stale) flash(e.message) }
  finally {
    changing = false
    if (session && task?.id === item.id && view === 'tasks') renderTask(task)
    if (session && !offline) refresh(false)
  }
}

// No address-book preload or IDs in page URLs. Member lookup needs a second explicit action.
function contactName(c) { return c.remark || c.display_name || c.nickname || c.target.id }
function contactTile(c) { return c.target.type === 'room' ? tile('group','info') : tile('person','good') }
function contactButton(c) {
  const btn = button('', 'record', () => showContact(c,true))
  btn.dataset.contact = ''
  const main = tag('span','main')
  main.append(tag('bdi','title',contactName(c)),tag('bdi','mono hint',c.target.id))
  btn.append(contactTile(c),main,c.target.type === 'room' ? pill('群聊','info') : pill(c.is_friend ? '好友' : '联系人','neutral'),icon('next'))
  return btn
}
$('search-form').onsubmit = event => { event.preventDefault(); searchContacts(false) }
$('more-contacts').onclick = () => searchContacts(true)
async function searchContacts(more) {
  if (offline) return
  const q = more ? query : $('search').value.trim()
  if (!q) { $('contact-count').textContent = '请输入搜索词。'; return }
  const curr = ++directoryRevision
  if (!more) {
    query = q; contacts = []; contact = cursor = undefined
    $('contact-list').replaceChildren()
    $('contact-detail').replaceChildren(placeholder('person','选择一位联系人'))
    $('view-contacts').classList.remove('selected')
  }
  $('contact-count').textContent = '正在查询微信通讯录…'
  $('more-contacts').hidden = true
  try {
    const page = await api('contacts', { q, cursor: more ? cursor : undefined })
    if (curr !== directoryRevision) return
    const items = page.items || []
    contacts.push(...items)
    cursor = page.next_cursor
    $('contact-count').textContent = contacts.length ? '已显示 ' + contacts.length + ' 项' : ''
    $('contact-list').append(...items.map(contactButton))
    $('more-contacts').hidden = !cursor
    if (!contacts.length) $('contact-list').append(placeholder('search','未找到联系人','试试完整的微信 ID 或备注。'))
    else if (!compact.matches && !contact) showContact(contacts[0],false)
  } catch (e) {
    if (curr !== directoryRevision || e === stale) return
    $('contact-count').textContent = e.message
    $('more-contacts').hidden = !more
  }
}
function showContact(c, follow) {
  if (follow) followDetail('contacts')
  contact = c; memberCursor = undefined
  all('[data-contact]').forEach((btn, i) => {
    if (contacts[i] === c) btn.setAttribute('aria-current','true')
    else btn.removeAttribute('aria-current')
  })
  const detail = $('contact-detail'), title = tag('div','detail-title'), room = c.target.type === 'room'
  title.append(contactTile(c),tag('h2','',contactName(c)))
  detail.replaceChildren(backButton('contacts'),title, codeLine(c.target.id), facts([
    ['类型', room ? '群聊' : c.is_friend ? '微信好友' : '联系人'],['备注', c.remark || '—'],
    [room ? '群名称' : '昵称',c.nickname || '—'],['刷新时间',dateTime(c.cached_at,true)]
  ]))
  if (!room) return
  const form = tag('form','search-form'), field = tag('div','field'), input = tag('input')
  input.id = 'member-search'; input.placeholder = '筛选群成员'; input.type = 'search'; input.maxLength = 256
  input.autocomplete = 'off'; input.setAttribute('aria-label','筛选群成员')
  field.append(input)
  const submit = tag('button','btn','查看成员')
  submit.id = 'show-members'; submit.disabled = offline; submit.dataset.remote = ''
  form.append(field,submit)
  const list = tag('div'); list.id = 'members'
  const more = button('加载更多成员','btn more', () => load(true))
  more.hidden = true; more.dataset.remote = ''
  const note = tag('p','hint'); note.setAttribute('role','status')
  detail.append(tag('h3','','群成员'),form,list,note,more)
  let term = ''
  async function load(append) {
    if (offline || submit.disabled) return
    if (!append) { term = input.value.trim(); memberCursor = undefined; list.replaceChildren() }
    more.hidden = submit.disabled = true; note.textContent = '正在读取群成员…'
    try {
      const page = await api('contacts',{ room:c.target.id, q:term, cursor:memberCursor })
      if (contact !== c || !list.isConnected) return
      memberCursor = page.next_cursor
      for (const m of page.items || []) {
        const row = tag('div','record'), main = tag('div','main')
        const line = tag('div','code')
        line.append(tag('bdi','mono',m.target.id),copyButton(m.target.id))
        main.append(tag('bdi','title',contactName(m)),line)
        row.append(contactTile(m),main)
        list.append(row)
      }
      note.textContent = list.childElementCount ? '已显示 ' + list.childElementCount + ' 位成员' : '未找到群成员。'
      more.hidden = !memberCursor
    } catch (e) { if (e !== stale) note.textContent = e.message }
    finally { submit.disabled = offline }
  }
  form.onsubmit = event => { event.preventDefault(); load(false) }
}


function renderSettings(data) {
  settings = data
  $('device').replaceChildren(facts([
    ['当前账号', data.account], ['账号批次', data.epoch], ['分身用户', data.user],
    ['微信构建号', data.wechat_build], ['适配器', data.adapter_id || '未连接'],
    ['服务版本', data.version], ['授权人数', data.people_count], ['配对到期', dateTime(data.expires_at)]
  ]),tag('p','explain','好友授权与智能体绑定请在 Hermes 的 WeChat Native 管理页修改。'))
  const clients = $('clients')
  clients.replaceChildren()
  for (const c of data.clients || []) {
    const record = tag('div','client'), row = tag('div','actions')
    row.append(tag('bdi','mono',c.id), pill(c.paired ? '已配对' : '未配对',c.paired ? 'good' : 'neutral'))
    record.append(row, tag('small','','最近事件 · ' + dateTime(c.last_activity_at,true)),
      tag('small','','已确认游标 ' + c.acked + '  /  最新游标 ' + c.latest))
    clients.append(record)
  }
  if (!clients.childElementCount) clients.append(placeholder('monitor','暂无客户端'))
  const storage = $('storage'), s = data.storage || {}
  storage.replaceChildren()
  for (const [label,used,limit] of [['常规附件',s.media_bytes,s.media_limit],['视频',s.video_bytes,s.video_limit]]) {
    if (!limit) continue
    const meter = tag('progress')
    meter.max = limit; meter.value = used || 0
    meter.setAttribute('aria-label',label + '占用')
    storage.append(facts([[label, size(used) + ' / ' + size(limit)]]),meter)
  }
  storage.append(facts([['本地账本',size(s.ledger_bytes)],['手机可用空间',size(s.free_bytes)]]))
  const capabilities = new Map(), directions = {send:'发送',receive:'接收',read:'读取'}
  for (const cap of data.capabilities || []) {
    if (!capabilities.has(cap.name)) capabilities.set(cap.name, [])
    capabilities.get(cap.name).push(cap)
  }
  const rows = []
  let available = 0
  for (const [name, group] of capabilities) {
    const label = name === 'voice' ? '微信语音转文字' : name === 'quote' ? '引用消息' : media[name] || name
    const enabled = group.filter(c => c.enabled)
    if (enabled.length) available++
    const info = tag('span')
    info.append(enabled.length ? pill(enabled.map(c => directions[c.direction] || c.direction).join(' · '),'good') :
      pill(group[0].disabled_reason === 'wechat_not_ready' ? '微信未就绪' : '暂不可用','neutral'))
    const limit = Math.max(...enabled.map(c => c.max_bytes || 0))
    if (limit > 0) info.append(tag('small','','单件上限 ' + size(limit)))
    rows.push([label,info])
  }
  $('cap-count').textContent = available + ' / ' + rows.length + ' 项可用'
  $('capabilities').replaceChildren(rows.length ? facts(rows) : placeholder('phone','未取得能力清单'))
  $('allow-test').checked = data.allow_test
  $('allow-reconcile').checked = data.allow_reconcile
  if (statusData) {
    statusData.allow_test = data.allow_test
    statusData.allow_reconcile = data.allow_reconcile
    $('test-send').disabled = !data.allow_test || offline || statusData.hook !== 'ready' || statusData.service !== 'ready'
  }
  preferenceState()
}
function preferenceState(note) {
  const disabled = !settings || changing || offline
  $('allow-test').disabled = $('allow-reconcile').disabled = disabled
  const dirty = settings && (settings.allow_test !== $('allow-test').checked || settings.allow_reconcile !== $('allow-reconcile').checked)
  $('save-settings').disabled = disabled || !dirty
  $('save-note').textContent = note || (dirty ? '更改尚未保存' : '')
}
async function loadSettings() {
  const screen = revision
  $('save-settings').disabled = $('allow-test').disabled = $('allow-reconcile').disabled = true
  $('save-note').textContent = '正在读取设置…'
  try {
    const data = await api('settings')
    if (screen === revision && !changing) renderSettings(data)
  } catch (e) { if (screen === revision && e !== stale) $('save-note').textContent = e.message }
}
$('preferences').onchange = () => preferenceState()
$('preferences').onsubmit = async event => {
  event.preventDefault()
  if (changing || offline || $('save-settings').disabled) return
  const active = session
  changing = true
  preferenceState('正在保存…')
  try {
    const data = await api('settings',{allow_test:$('allow-test').checked, allow_reconcile:$('allow-reconcile').checked})
    changing = false
    renderSettings(data)
    $('save-note').textContent = '已保存'
    refresh(false)
  } catch (e) {
    if (active === session && e !== stale) { changing = false; preferenceState(e.message) }
  }
}
$('export').onclick = async () => {
  if (offline || $('export').disabled) return
  $('export').disabled = true
  try {
    const file = await api('export')
    const link = tag('a')
    link.href = URL.createObjectURL(file)
    link.download = 'wechat-native-diagnostics.json'
    document.body.append(link); link.click(); link.remove()
    setTimeout(() => URL.revokeObjectURL(link.href), 30000)
  } catch (e) { if (e !== stale) flash(e.message) }
  finally { $('export').disabled = offline }
}

function dialog(title, ...content) {
  $('dialog-title').textContent = title
  $('dialog-error').textContent = ''
  $('dialog-body').replaceChildren(...content)
  $('dialog-actions').replaceChildren()
  $('close').disabled = false
  $('modal').showModal()
}
$('close').onclick = () => $('modal').close()
$('modal').oncancel = e => { if ($('close').disabled) e.preventDefault() }
function confirmAction(id, label, submit) {
  const cancel = button('取消','btn',() => $('modal').close())
  const confirm = button(label,'btn primary',async () => {
    if (changing || confirm.disabled) return
    const active = session
    changing = confirm.disabled = cancel.disabled = $('close').disabled = true
    $('dialog-error').textContent = ''
    try { await submit() }
    catch (e) { if (e !== stale) $('dialog-error').textContent = e.message }
    finally {
      if (active === session) {
        changing = confirm.disabled = cancel.disabled = $('close').disabled = false
        if (!offline && statusData) $('test-send').disabled = !statusData.allow_test || statusData.hook !== 'ready' || statusData.service !== 'ready'
      }
    }
  })
  confirm.id = id
  $('dialog-actions').append(cancel,confirm)
}
$('diagnose').onclick = async () => {
  const progress = tag('p','muted','正在检查手机服务与分身连接…')
  dialog('连接诊断',progress)
  try {
    const data = await api('diagnostics',{})
    if (!acceptStatus(data) || !progress.isConnected || !$('modal').open) return
    const body = $('dialog-body')
    body.replaceChildren(health(data))
    for (const issue of data.issues || []) body.append(tag('h3','subhead',issue.title),tag('p','muted',issue.hint))
    if (!data.issues?.length) body.append(tag('p','quote','连接正常，未发现需要处理的问题。'))
    $('dialog-actions').append(button('完成','btn primary',() => $('modal').close()))
  } catch (e) {
    if (e !== stale && progress.isConnected) { progress.remove(); $('dialog-error').textContent = e.message }
  }
}
$('test-send').onclick = () => {
  if (changing || offline || !statusData?.allow_test) return
  dialog('发送测试消息',tag('p','','将从微信分身向文件传输助手发送以下文字。'),
    tag('p','quote','WeChat Native · 文件传输助手连通性测试'),
    tag('p','hint',testKey ? '沿用上次的测试编号。若已受理，只会取回原任务。' : '每 30 秒最多测试一次，发送后可查看微信回执。'))
  confirmAction('confirm-test','确认发送',async () => {
    if (offline) throw new Error(errors.offline)
    // Keep the original key after any ambiguous response. Never retry in the background.
    if (!testKey) testKey = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2,'0')).join('')
    const item = await api('test',{confirm:'filehelper', key:testKey})
    testKey = undefined
    $('modal').close()
    goTasks('all',item.id)
    refresh(false)
  })
}
$('logout').onclick = () => {
  if (changing) return
  dialog('退出此浏览器',tag('p','','退出会立即撤销当前配对。下次打开需重新输入配对码，手机服务继续运行。'))
  confirmAction('confirm-logout','确认退出',async () => { await api('logout',{}); lock() })
}
api('session').then(start).catch(e => lock(e === stale || e.message === errors.session_expired ? '' : e.message))
