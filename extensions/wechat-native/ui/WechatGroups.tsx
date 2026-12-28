import { type FormEvent, useCallback, useEffect, useRef, useState } from 'react'

import { hermesApiAs } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { RefreshCw, Search, ShieldCheck } from '@/lib/icons'

export function refreshWechatProfiles() {
  void import('@/store/profile').then(({ refreshProfiles }) => refreshProfiles()).catch(() => undefined)
  void import('@/store/fleet-roster').then(({ refreshFleetRoster }) => refreshFleetRoster({ force: true })).catch(() => undefined)
}

type Room = { room: string; nickname: string }
type Grant = Room & { profile: string; model: string }
type Directory = { items: Room[]; next_cursor: string }
type Server = {
  name: string; host: string; eligible: boolean; approved: boolean; fingerprint: string
  imported?: boolean; operations?: string[]
  insecure_lan?: boolean; reason?: string; protocol?: string; has_ca?: boolean; download_origins?: string[]
}
type Permissions = { available?: Server[]; mcp: Server[]; ready: boolean; message: string }
export type GroupState = {
  room_scope?: string
  rooms?: Grant[]
  profiles: string[]
  available?: string[]
  reserved?: Record<string, string>
  bindings: { profile: string; wxid: string; nickname?: string; remark?: string }[]
  online: boolean
  sync_pending?: boolean
}

type Props = {
  state: GroupState
  route: string | null
  stillTargeted: () => boolean
  disabled: boolean
  onChanging: (saving: boolean) => void
  onRefresh: () => Promise<void>
}

type Edit = { kind: 'bind'; grant: Room } | { kind: 'model' | 'revoke' | 'services'; grant: Grant }
type Request = <T>(action: string, body: object) => Promise<T>
const caption = 'text-xs leading-5 text-muted-foreground'
const row = 'flex min-w-0 flex-wrap items-center justify-between gap-2 py-2.5'
const select = 'min-h-9 w-full min-w-0 rounded-md border border-border bg-background px-2 text-sm text-foreground'
const label = 'grid min-w-0 gap-1.5 text-xs font-medium'
const roomId = /^[a-zA-Z0-9_-]{1,128}@chatroom$/
const services = [
  ['tg_channels', 'Telegram 频道', 'https://内网IP:18876/mcp'],
  ['shiyun_quark', '夸克网盘', 'http://内网IP:18892/mcp'],
  ['shiyun_uc', 'UC 网盘', 'http://内网IP:8766/mcp'],
  ['video2gif', '视频转 GIF', 'http://内网IP:18796/mcp'],
  ['alist_guest', 'AList 访客只读', 'http://内网IP:5279'],
  ['alist', 'AList 访客只读 · 兼容名称', 'http://内网IP:5248/mcp']
] as const
const isGuest = (id: string) => id === 'alist_guest' || id === 'alist'

function RoomIdentity({ value }: { value: Room }) {
  return (
    <div className="grid min-w-0 flex-1 basis-36 gap-0.5">
      <bdi className="break-all text-sm font-medium">{value.nickname || '未命名群聊'}</bdi>
      <bdi className="select-text break-all font-mono text-xs text-muted-foreground" dir="ltr">{value.room}</bdi>
    </div>
  )
}

// No response text is displayed here. In particular, never render a rejected
// credential, an endpoint URL, or the contents of a transport exception.
function problem(error: unknown, fallback: string) {
  if (error instanceof Error && 'body' in error && typeof error.body === 'string') {
    try {
      const { detail } = JSON.parse(error.body)
      if (detail === '已撤销群授权，档案清理待重试，请核对档案身份') return detail
      if (detail === 'not_owner') return '请在本人登录的主智能体中管理群授权。'
      if (detail === 'binding_changed') return '配对已变更，请刷新群授权列表。'
      if (detail === 'check_group_config') return '请核对内网地址、群专属凭据和 CA 文件路径。配置已变更时，请先重新检查。'
      if (detail === 'group_bad_token') return '请填写有效的 Bearer 令牌，去掉开头的 Bearer 和空格。'
      if (detail === 'group_bad_ca') return '请上传 CA 公开证书，或核对该档案 mcp-ca 目录中文件的路径与权限。'
      if (detail === 'group_bad_pem') return '证书未通过检查。请使用 PEM 格式的公开 CA 证书，不要上传服务端证书或私钥。'
      if (detail === 'group_stale') return '服务配置已变化，请重新检查。'
      if (detail === 'group_shared_key') return '此凭据与其他服务或档案共用，请核对服务地址并使用专属令牌。'
      if (detail === 'group_bad_host') return '请输入可信内网 IP，不能使用主机名或回环地址。'
      if (detail === 'group_bad_path') return '请使用 /mcp 地址。AList guest 也可填写根地址或 /api/fs。'
      if (detail === 'group_bad_origins') return '额外下载地址只填内网协议、IP 和端口，去掉网址末尾的斜杠和路径。'
      if (detail === '手机暂不支持群授权，请更新分身 Hook 和守护进程') return detail
      if (detail === '群授权已变化，请刷新后再操作') return detail
    } catch { /* Leave the local fallback intact. */ }
  }
  return fallback
}

export function WechatGroups({ state, route, stillTargeted, disabled, onChanging, onRefresh }: Props) {
  const [query, setQuery] = useState('')
  const [page, setPage] = useState<Directory>()
  const [edit, setEdit] = useState<Edit>()
  const [profile, setProfile] = useState('')
  const [model, setModel] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState<'search' | 'save' | 'mcp'>()
  const seq = useRef(0)
  const writing = useRef(false)
  useEffect(() => () => { seq.current++ }, [])

  const request = useCallback(async <T,>(action: string, body: object) => {
    if (!stillTargeted() || !state.room_scope) throw new Error()
    const result = await hermesApiAs<T>({ connectionId: route, profile: 'default' }, {
      path: '/api/plugins/wechat_native/rooms/' + action + '?profile=default', method: 'POST',
      body: { ...body, room_scope: state.room_scope }, timeoutMs: 30000
    })
    if (!stillTargeted()) throw new Error()
    return result
  }, [route, state.room_scope, stillTargeted])

  const rooms = state.rooms ?? []
  const used = new Set(['default', ...state.bindings.map(b => b.profile), ...rooms.map(r => r.profile)])
  const profiles = state.profiles.filter(p => !used.has(p) && (state.available?.includes(p)
    || (edit && state.reserved?.[p] === edit.grant.room)))
  const lock = Boolean(busy || disabled)
  const changingMcp = useCallback((saving: boolean) => {
    setBusy(saving ? 'mcp' : undefined)
    onChanging(saving)
  }, [onChanging])

  function begin(next?: Edit) {
    seq.current++
    setEdit(next)
    setProfile('')
    setModel(next?.kind === 'model' ? next.grant.model : '')
    setError('')
    setNotice('')
  }

  async function search(cursor = '') {
    if (lock || !state.online) return
    const current = ++seq.current
    setBusy('search')
    setError('')
    setNotice('')
    if (!cursor) setPage(undefined)
    try {
      const result = await request<Directory>('search', { q: query.trim(), cursor })
      if (current !== seq.current) return
      if (typeof result.next_cursor !== 'string' || (cursor && cursor === result.next_cursor)) throw new Error()
      const items = result.items.filter(r => typeof r.room === 'string' && roomId.test(r.room))
      const merged = new Map([...(cursor ? page?.items ?? [] : []), ...items].map(r => [r.room, r]))
      setPage({ items: [...merged.values()], next_cursor: result.next_cursor })
    } catch (err) {
      if (current === seq.current) setError(problem(err, '群聊查询失败，请确认手机分身在线。'))
    } finally {
      if (current === seq.current) setBusy(undefined)
    }
  }

  async function save() {
    if (lock || writing.current || !edit || edit.kind === 'services') return
    const { kind, grant } = edit
    const current = ++seq.current
    writing.current = true
    onChanging(true)
    setBusy('save')
    setError('')
    try {
      const result = await request<{ profile?: string; model?: string; revoked?: boolean }>(kind, {
        room: grant.room, profile: edit.kind === 'bind' ? profile : edit.grant.profile,
        ...(kind === 'revoke' ? {} : { model: model.trim() })
      })
      if (current !== seq.current) return
      if (!(kind === 'bind' ? result.profile && result.profile !== 'default' :
        kind === 'model' ? result.model : result.revoked === true)) throw new Error()
      if (kind !== 'model' && stillTargeted()) refreshWechatProfiles()
      setNotice({ bind: '已开启群智能体。可在「群资源服务」中直接绑定并放行已有服务。', model: '已保存群模型。',
        revoke: '已撤销群授权并删除群专属档案和历史会话。' }[kind])
    } catch (err) {
      if (current !== seq.current) return
      setError(problem(err, kind === 'revoke' ? '请核对授权列表。若手机离线，本地撤销后仍需等待手机同步。'
        : kind === 'model' ? '未能确认群模型变更，请核对模型 ID 和档案。'
          : '未能确认授权，请核对群 ID、手机版本和档案安全设置。'))
    } finally {
      writing.current = false
      if (current === seq.current) {
        setEdit(undefined)
        setQuery('')
        setPage(undefined)
        setBusy(undefined)
        onChanging(false)
        if (stillTargeted()) await onRefresh()
      }
    }
  }

  const exactId = query.trim()
  const canUseId = roomId.test(exactId) && !rooms.some(g => g.room === exactId) && !page?.items.some(r => r.room === exactId)

  return (
    <section aria-label="微信群授权" className="mt-4 min-w-0 rounded-xl border border-border bg-background p-4 text-sm text-foreground">
      <div className="flex flex-wrap items-center gap-2">
        <ShieldCheck aria-hidden className="size-4 text-primary" />
        <h4 className="mr-auto font-semibold">群智能体</h4>
        <span className={caption}>已授权 {rooms.length} 个群</span>
        <Button aria-label="刷新群授权列表" disabled={lock || Boolean(edit)} onClick={() => void onRefresh()}
          size="icon-xs" type="button" variant="ghost"><RefreshCw aria-hidden /></Button>
      </div>
      <p className={'mt-2 ' + caption}>全群成员都可 @ 机器人，包括非好友。每个人的上下文独立，会话平铺在该群智能体下。只有管理员引用机器人自己的消息时可省略 @。</p>
      <p className={caption}>管理员在这里也使用群档案。群智能体不读取个人记忆，只能把资源发回当前群。</p>
      <details className={'mt-1 ' + caption}>
        <summary className="cursor-pointer font-medium text-foreground">使用条件与管理员私聊命令</summary>
        <p>请在 Hermes 启用多智能体托管。群授权独立于好友授权。引用群友的消息、图片或文件时请同时 @ 机器人。</p>
        <code className="block whitespace-pre-wrap break-all">/群授权列表{'\n'}/群授权 群ID [档案名]{'\n'}/群模型 群ID 模型ID{'\n'}/群撤销 群ID</code>
      </details>
      {state.sync_pending && <p className="mt-2 text-xs text-destructive" role="status">手机授权名单待同步</p>}
      {notice && <p className="mt-2 text-xs text-primary" role="status">{notice}</p>}
      {error && <p className="mt-2 text-xs text-destructive" role="alert">{error}</p>}
      <fieldset className="mt-3 min-w-0" disabled={disabled}>
        {!edit ? (
          <>
            <div className="flex flex-wrap items-center gap-2">
              <Input aria-label="搜索微信群" className="min-w-0 flex-1 basis-40" disabled={lock || !state.online}
                maxLength={256} onChange={e => { setQuery(e.currentTarget.value); setPage(undefined); setError('') }}
                onKeyDown={e => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing) { e.preventDefault(); void search() }
                }} placeholder="群名或完整的 xxx@chatroom" type="search" value={query} />
              <Button disabled={lock || !state.online} loading={busy === 'search'} onClick={() => void search()}
                size="sm" type="button" variant="secondary"><Search aria-hidden /> {query.trim() ? '搜索群聊' : '浏览群聊'}</Button>
            </div>
            {!state.online && <p className={'mt-2 ' + caption}>分身离线。仍可管理现有档案，撤销后手机将在恢复连接时同步。</p>}
            {canUseId && (
              <Button className="mt-2" disabled={lock || !state.online} onClick={() => begin({ kind: 'bind', grant: { room: exactId, nickname: '' } })}
                size="sm" type="button" variant="outline">使用完整群 ID</Button>
            )}
            {page && (
              <div className="mt-2 max-h-64 divide-y divide-border overflow-auto rounded-lg bg-muted/40 px-3">
                {!page.items.length && <p className={'py-3 ' + caption}>没有找到群聊。可输入完整群 ID，或继续浏览下一页。</p>}
                {page.items.map(item => (
                  <div className={row} key={item.room}>
                    <RoomIdentity value={item} />
                    {rooms.some(g => g.room === item.room) ? <span className={caption}>已授权</span> : (
                      <Button disabled={lock || !state.online} onClick={() => begin({ kind: 'bind', grant: item })}
                        size="sm" type="button">授权此群</Button>
                    )}
                  </div>
                ))}
                {page.next_cursor && <Button className="my-2" disabled={lock} onClick={() => void search(page.next_cursor)}
                  size="sm" type="button" variant="outline">加载更多群聊</Button>}
              </div>
            )}
            {!rooms.length && <p className={'mt-3 ' + caption}>尚未开启群智能体。选择群聊后可自动创建专属档案。</p>}
            <div className="mt-2 max-h-96 divide-y divide-border overflow-auto">
              {rooms.map(g => (
                <div className="grid min-w-0 gap-2 py-3" key={g.room}>
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <RoomIdentity value={g} />
                    <div className="min-w-0 break-all text-xs">
                      <bdi className="font-medium text-primary">{g.profile}</bdi>
                      <bdi className="block text-muted-foreground">{g.model || '模型待核实'}</bdi>
                    </div>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    <Button disabled={lock} onClick={() => begin({ kind: 'services', grant: g })} size="sm" type="button" variant="outline">群资源服务</Button>
                    <Button disabled={lock} onClick={() => begin({ kind: 'model', grant: g })} size="sm" type="button" variant="secondary">切换模型</Button>
                    <Button disabled={lock} onClick={() => begin({ kind: 'revoke', grant: g })} size="sm" type="button" variant="ghost">撤销群授权</Button>
                  </div>
                </div>
              ))}
            </div>
          </>
        ) : (
          <div className="grid min-w-0 gap-3 rounded-lg bg-muted/50 p-3">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <RoomIdentity value={edit.grant} />
              {edit.kind !== 'bind' && <bdi className="break-all text-xs font-medium text-primary">{edit.grant.profile}</bdi>}
              <Button disabled={lock} onClick={() => begin()} type="button" size="sm" variant="ghost">返回群列表</Button>
            </div>
            {edit.kind === 'bind' && (
              <>
                <label className={label}>群专属档案
                  <select className={select} disabled={lock} value={profile} onChange={e => setProfile(e.currentTarget.value)}>
                    <option value="">自动创建独立群档案</option>
                    {profiles.map(name => <option key={name} value={name}>{name}</option>)}
                  </select>
                </label>
                <p className={caption}>{profile ? '请使用无私人数据的独立档案，关闭长期记忆、通用工具、插件和 MCP。' :
                  '新档案默认关闭长期记忆，不继承个人 MCP。可在 Hermes「智能体」中编辑该档案的 SOUL.md 和模型提供方。'}</p>
              </>
            )}
            {(edit.kind === 'model' || edit.kind === 'bind') && (
              <label className={label}>群模型 ID
                <Input aria-label="群模型 ID" autoComplete="off" className="min-w-0" disabled={lock} maxLength={256}
                  onChange={e => setModel(e.currentTarget.value)} placeholder={edit.kind === 'bind' ? '可留空，沿用档案模型' : '当前提供方支持的模型 ID'}
                  value={model} />
              </label>
            )}
            {edit.kind === 'model' && <p className={caption}>只更改该群档案的模型。请填写当前提供方支持的模型 ID，更换提供方或编辑 SOUL.md 可前往 Hermes「智能体」。</p>}
            {edit.kind === 'revoke' && (
              <p className={caption}>撤销后停止全群接入，并直接删除该群专属档案与历史会话。此操作不可恢复。管理员和已授权好友恢复各自的个人授权规则。</p>
            )}
            {edit.kind === 'services' ? (
              <GroupServices grant={edit.grant} onChanging={changingMcp} request={request} />
            ) : (
              <div className="flex justify-end">
                <Button disabled={lock || (edit.kind === 'bind' && (!state.online || Boolean(profile && !profiles.includes(profile))))
                  || (edit.kind === 'model' && (!model.trim() || model.trim() === edit.grant.model))}
                  loading={busy === 'save'} onClick={() => void save()} size="sm" type="button"
                  variant={edit.kind === 'revoke' ? 'destructive' : 'default'}>
                  {edit.kind === 'bind' ? '开启群智能体' : edit.kind === 'model' ? '保存群模型' : '确认撤销群授权'}
                </Button>
              </div>
            )}
          </div>
        )}
      </fieldset>
    </section>
  )
}

type ResourceEdit = { action: 'decision' | 'remove' | 'replace'; server: Server } | { action: 'add' }
type Connection = {
  server: string; url: string; token: string; ca: string; ca_pem: string; protocol: string; download_origins: string[]
  fingerprint: string; remove: boolean
}

function GroupServices({ grant, request, onChanging }: {
  grant: Grant; request: Request; onChanging: (saving: boolean) => void
}) {
  const [view, setView] = useState<Permissions>()
  const [edit, setEdit] = useState<ResourceEdit>()
  const [error, setError] = useState('')
  const [pending, setPending] = useState(true)
  const current = useRef(0)
  const writing = useRef(false)

  const update = useCallback(async (action: 'permissions' | 'mcp' | 'configure' | 'link', fields: object = {}) => {
    if (writing.current) return
    const seq = ++current.current
    if (action !== 'permissions') {
      writing.current = true
      onChanging(true)
    }
    setPending(true)
    setError('')
    setEdit(undefined)
    try {
      const result = await request<Permissions>(action, { room: grant.room, profile: grant.profile, ...fields })
      if (seq !== current.current) return
      if (!Array.isArray(result.mcp) || typeof result.ready !== 'boolean') throw new Error()
      setView(result)
    } catch (err) {
      if (seq !== current.current) return
      setView(undefined)
      setError(problem(err, action === 'permissions' ? '请核对群档案及授权是否有效。' : '操作结果尚未核实。请重新检查，避免重复提交。'))
    } finally {
      if (seq === current.current) {
        setPending(false)
        if (writing.current) { writing.current = false; onChanging(false) }
      }
    }
  }, [grant.profile, grant.room, onChanging, request])

  useEffect(() => {
    void update('permissions')
    return () => { current.current++ }
  }, [update])

  const choices = view?.available?.filter(s => !view.mcp.some(old => old.name === s.name)) ?? []
  const remaining = services.filter(([id]) => !view?.mcp.some(s => s.name === id))
  const selected = edit && edit.action !== 'add' ? edit.server : undefined

  return (
    <div className="grid min-w-0 gap-2 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h5 className="font-medium">群资源服务</h5>
        <Button disabled={pending || Boolean(edit)} onClick={() => void update('permissions')} size="xs" type="button" variant="ghost">
          <RefreshCw aria-hidden /> 重新检查
        </Button>
      </div>
      <p className={caption}>默认不接入 MCP。放行后全群都可通过 @ 使用该服务。下载的文件只发回本群，群智能体不能浏览主机文件或主动代发。</p>
      {error && <p className="text-destructive" role="alert">{error}</p>}
      {pending && <p className={caption} role="status">正在核对服务与权限…</p>}
      {!pending && view && (
        <>
          {!view.ready && view.message && <p className="break-all text-destructive">{view.message}</p>}
          {!edit ? (
            <>
              <h6 className="mt-1 font-medium">来自主智能体</h6>
              {choices.length === 0 && <p className={caption}>暂无可新增的安全资源服务。</p>}
              {choices.map(s => (
                <div className="grid min-w-0 gap-1 rounded-md border border-border bg-background p-2.5" key={s.name}>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="min-w-0 break-all font-medium">
                      {services.find(([id]) => id === s.name)?.[1] ?? '只读资源查询'} · <bdi>{s.name}</bdi>
                    </span>
                    <Button aria-label={'绑定并放行 ' + s.name} onClick={() => void update('link',
                      { server: s.name, fingerprint: s.fingerprint })} size="xs" type="button">绑定并放行</Button>
                  </div>
                  <Endpoint server={s} />
                  {isGuest(s.name) && <p className={caption}>仅匿名访客只读，不使用管理员凭据。</p>}
                </div>
              ))}
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className={caption}>已放行 {view.mcp.filter(s => s.approved).length} / {view.mcp.length}</p>
                {remaining.length > 0 && <Button onClick={() => setEdit({ action: 'add' })}
                  size="sm" type="button" variant="outline">自定义添加（高级）</Button>}
              </div>
              {view.mcp.map(s => (
                <div className="grid min-w-0 gap-1 rounded-md bg-background p-2.5" key={s.name}>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <bdi className="break-all font-medium">{s.name}</bdi>
                    <span className={s.approved ? 'text-primary' : 'text-muted-foreground'}>{s.approved ? '已放行' : s.eligible ? '待放行' : '不可放行'}</span>
                  </div>
                  <Endpoint server={s} />
                  <div className="flex flex-wrap justify-end gap-1.5">
                    {(s.imported || services.some(([name]) => name === s.name)) && (
                      <>
                        <Button aria-label={'删除 ' + s.name} onClick={() => setEdit({ action: 'remove', server: s })}
                          size="xs" type="button" variant="ghost">删除</Button>
                        {!s.imported && <Button aria-label={'替换 ' + s.name} onClick={() => setEdit({ action: 'replace', server: s })}
                          size="xs" type="button" variant="outline">替换</Button>}
                      </>
                    )}
                    {(s.eligible || s.approved) && (
                      <Button aria-label={(s.approved ? '撤销放行 ' : '放行 ') + s.name}
                        onClick={() => setEdit({ action: 'decision', server: s })} size="xs" type="button"
                        variant={s.approved ? 'outline' : 'default'}>{s.approved ? '撤销放行' : '放行'}</Button>
                    )}
                  </div>
                </div>
              ))}
            </>
          ) : edit.action === 'add' || edit.action === 'replace' ? (
            <EndpointForm available={remaining} previous={selected} cancel={() => setEdit(undefined)}
              save={body => void update('configure', body)} />
          ) : (
            <div className="grid min-w-0 gap-2 rounded-md bg-background p-3">
              <bdi className="break-all font-medium">{edit.server.name}</bdi>
              <Endpoint server={edit.server} />
              <p className={caption}>配置指纹 <code>{edit.server.fingerprint.slice(0, 16)}</code></p>
              <p className="leading-5">{edit.action === 'remove' ? '从本群档案删除该服务及专属凭据。其他群不受影响。' :
                edit.server.approved ? '撤销后，本群将无法继续使用此资源服务。' :
                  isGuest(edit.server.name) ? '请核实 AList 使用匿名 guest 只读权限，且反向代理未注入管理员身份。群友均可查询和下载公开文件。' :
                    '请确认该服务只可访问适合向全群公开的资源，并核对上面的地址。'}</p>
              <div className="flex flex-wrap justify-end gap-2">
                <Button onClick={() => setEdit(undefined)} size="sm" type="button" variant="ghost">取消</Button>
                <Button onClick={() => {
                  const { name, fingerprint, approved } = edit.server
                  if (edit.action === 'remove') {
                    void update('configure', { server: name, fingerprint, remove: true,
                      token: '', url: '', protocol: '', ca: '', ca_pem: '', download_origins: [] })
                  } else {
                    void update('mcp', { server: name, fingerprint, approved: !approved })
                  }
                }} size="sm" type="button" variant={edit.action === 'remove' || edit.server.approved ? 'destructive' : 'default'}>
                  {edit.action === 'remove' ? '确认删除' : edit.server.approved ? '确认撤销放行' : '确认放行'}
                </Button>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  )
}

function Endpoint({ server }: { server: Server }) {
  return (
    <div className={'min-w-0 break-all ' + caption}>
      {server.imported && server.approved && <p>引用主智能体配置</p>}
      {Boolean(server.operations?.length) && <p>只读操作 {server.operations?.join('、')}</p>}
      {server.host && <p><bdi dir="ltr">{server.host}</bdi> · {server.protocol === 'legacy' ? 'legacy' : '自动'}{server.has_ca ? ' · 已配置 CA' : ''}</p>}
      {server.download_origins?.map(origin => <p key={origin}>下载地址 <bdi dir="ltr">{origin}</bdi></p>)}
      {server.reason && <p className="text-destructive">{server.reason}</p>}
      {server.insecure_lan && <p className="text-destructive">此服务通过 HTTP 明文传输凭据，仅在可信内网放行。</p>}
    </div>
  )
}

function EndpointForm({ available, previous, save, cancel }: {
  available: ReadonlyArray<typeof services[number]>
  previous?: Server
  save: (body: Connection) => void
  cancel: () => void
}) {
  const [server, setServer] = useState<string>(previous?.name ?? available[0]?.[0] ?? '')
  const [url, setUrl] = useState('')
  const secret = useRef<HTMLInputElement>(null)
  const cert = useRef<HTMLInputElement>(null)
  const [pem, setPem] = useState('')
  const [reading, setReading] = useState(false)
  const [badCert, setBadCert] = useState(false)
  const guest = isGuest(server)
  const secure = url.trim().startsWith('https://')

  function clearCertificate() {
    if (cert.current) cert.current.value = ''
    setReading(false)
    setBadCert(false)
    setPem('')
  }

  function certificate(file?: File) {
    setReading(false)
    setPem('')
    setBadCert(false)
    if (!file) return
    if (!file.size || file.size > 65536 || !/\.(pem|crt)$/i.test(file.name)) { setBadCert(true); return }
    setReading(true)
    const reader = new FileReader()
    reader.onloadend = () => {
      if (cert.current?.files?.[0] !== file) return
      setReading(false)
      const text = reader.result
      // Do not upload private keys, extra text or other PEM object types.
      // The server parses the DER and checks that each block is a CA.
      if (typeof text === 'string' && text.trim() && !text.replace(
        /-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----/g, ''
      ).trim()) setPem(text)
      else setBadCert(true)
    }
    reader.readAsText(file)
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (reading || badCert) return
    const form = event.currentTarget
    const value = (name: string) => (form.elements.namedItem(name) as HTMLInputElement | null)?.value.trim() ?? ''
    const token = guest ? '' : secret.current?.value.trim() ?? ''
    if (secret.current) secret.current.value = ''
    save({ server, token, url: url.trim(), protocol: value('protocol'), ca: secure && !pem ? value('ca') : '',
      ca_pem: secure ? pem : '',
      download_origins: [...new Set(value('origins').split(/[,，\s]+/).filter(Boolean))],
      fingerprint: previous?.fingerprint ?? '', remove: false })
  }

  return (
    <form autoComplete="off" className="grid min-w-0 gap-2 rounded-md bg-background p-3" onSubmit={submit}>
      {previous ? (
        <>
          <h6 className="break-all font-medium">替换 {previous.name}</h6>
          <Endpoint server={previous} />
          <p className={caption}>请重新填写完整配置。旧凭据不会回填或转发到新地址。保存后需重新放行。</p>
        </>
      ) : (
        <label className={label}>服务类型
          <select className={select} onChange={e => {
            if (secret.current) secret.current.value = ''
            clearCertificate()
            setUrl('')
            setServer(e.currentTarget.value)
          }} value={server}>
            {available.map(([id, name]) => <option key={id} value={id}>{name} · {id}</option>)}
          </select>
        </label>
      )}
      <div className="grid min-w-0 gap-2" key={server}>
        <label className={label}>服务地址
          <Input autoComplete="off" dir="ltr" maxLength={512} onChange={e => {
            if (!e.currentTarget.value.trim().startsWith('https://')) clearCertificate()
            setUrl(e.currentTarget.value)
          }}
            placeholder={services.find(([id]) => id === server)?.[2]} required type="url" value={url} />
        </label>
        {guest ? (
          <p className={caption}>仅使用公开的 AList guest 只读接口。可填站点根地址或匿名 /mcp 地址。</p>
        ) : (
          <>
            <label className={label}>Bearer 凭据
              <Input autoComplete="new-password" dir="ltr" maxLength={4096} placeholder="只填令牌，不含 Bearer 前缀" ref={secret} required type="password" />
            </label>
            {url.trim().startsWith('http://') && <p className="text-destructive">HTTP 明文传输，请仅填写可信内网 IP。</p>}
          </>
        )}
        <label className={label}>协议模式
          <select className={select} defaultValue={previous?.protocol ?? (server === 'tg_channels' ? 'legacy' : 'auto')} name="protocol">
            <option value="auto">自动</option><option value="legacy">legacy</option>
          </select>
        </label>
        {secure && (
          <div className="grid min-w-0 gap-2">
            <label className={label}>上传 CA 证书
              <input accept=".pem,.crt" className="min-w-0 max-w-full cursor-pointer text-xs file:mr-2 file:rounded-md file:border file:border-border file:px-2 file:py-1.5"
                onChange={e => certificate(e.currentTarget.files?.[0])} ref={cert} type="file" />
            </label>
            <p className={caption}>自签 HTTPS 可选用不超过 64 KiB 的 PEM 格式公开 CA 证书。服务证书须匹配连接 IP。</p>
            {reading && <p role="status">正在读取证书…</p>}
            {badCert && <p className="text-destructive" role="alert">请仅选择 .pem 或 .crt 格式的公开 CA 证书，不能包含私钥。</p>}
            {pem && <p className="text-primary" role="status">已选择公开证书，保存时将在群档案中校验。</p>}
            {(pem || badCert || reading) ? (
              <Button onClick={clearCertificate} size="sm" type="button" variant="outline">清除所选证书</Button>
            ) : (
              <label className={label}>CA 证书路径
                <Input autoComplete="off" dir="ltr" maxLength={512} name="ca" placeholder="已存证书可填该档案 mcp-ca 下的绝对路径" />
              </label>
            )}
          </div>
        )}
        <label className={label}>额外下载地址
          <Input autoComplete="off" dir="ltr" maxLength={2048} name="origins" placeholder="可选，内网协议、IP 和端口，多个用逗号分隔" />
        </label>
        <p className={caption}>保存仅写入该群档案。核对服务和下载地址后，再单独放行。</p>
      </div>
      <div className="flex flex-wrap justify-end gap-2">
        <Button onClick={() => {
          if (secret.current) secret.current.value = ''
          cancel()
        }} size="sm" type="button" variant="ghost">取消</Button>
        <Button disabled={badCert || reading} size="sm" type="submit">保存配置</Button>
      </div>
    </form>
  )
}
