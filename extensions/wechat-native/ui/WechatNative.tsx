import { SiWechat } from '@icons-pack/react-simple-icons'
import { useStore } from '@nanostores/react'
import { type FormEvent, useCallback, useEffect, useId, useRef, useState } from 'react'

import { $apiRequestScope, hermesApiAs, type ProfileScope, type ResolvedOwner } from '@/api/client'
import { pluginRest } from '@/api/plugins'
import { StatusDot } from '@/components/status-dot'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { Link2, RefreshCw, Search, ShieldCheck } from '@/lib/icons'
import { cn } from '@/lib/utils'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $focusedAgentOwner } from '@/store/focused-agent'
import { $settingsScopeProfile } from '@/store/settings-scope'
import { $gatewayRestarting, runGatewayRestart, watchGatewayRestartOutcome } from '@/store/system-actions'

import { connectionTargetKey } from '../../../electron/connection-target'
import { useSettingsOwner } from '../settings/profile-scope'
import { type GroupState, refreshWechatProfiles, WechatGroups } from './WechatGroups'

type Friend = { wxid: string; nickname?: string; remark?: string }
type Contact = Omit<Friend, 'wxid'> & { target: { id: string; type: string }; is_friend: boolean }
type Snapshot = GroupState & {
  owner_dm_only: boolean
  friends_enabled?: boolean
  admin: string
  profile: string
}
type Edit = { kind: 'bind' | 'owner' | 'revoke'; friend: Friend; profile: string; previous?: string }
type Server = { name: string; host: string; fingerprint: string; eligible: boolean; approved: boolean; insecure_lan?: boolean; reason?: string }
type Permissions = { tools: string[]; mcp: Server[]; ready: boolean; message: string }

const plugin = 'wechat_native'
const caption = 'text-xs leading-5 text-muted-foreground'
const row = 'flex min-w-0 flex-wrap items-center justify-between gap-2 py-2.5'
const selectClass = 'min-h-9 w-full min-w-0 max-w-full rounded-md border border-border bg-background px-2 text-sm text-foreground'
const tools: Record<string, string> = {
  web: '网页检索', vision: '识图', image_gen: '生成图片', memory: '记忆', session_search: '会话搜索',
  todo: '待办', clarify: '追问'
}

export function needsWechatNativeSetup(platforms: readonly { id: string }[] | null, scope: ProfileScope) {
  const profile = typeof scope === 'object' ? scope?.profile ?? 'default' : scope
  return profile === 'default' && platforms !== null && !platforms.some(platform => platform.id === plugin)
}

// A successful enrollment immediately changes the platform registry. Keep
// the open form mounted through that refresh so the owner can be selected.
export function useWechatNativeSetup(platforms: readonly { id: string }[] | null, scope: ProfileScope, className?: string) {
  const [openScope, setOpenScope] = useState<string>()
  const key = JSON.stringify(scope ?? null)
  const expanded = openScope === key
  if (!expanded && !needsWechatNativeSetup(platforms, scope)) return null

  return (
    <details className={cn('min-w-0 rounded-xl border border-border bg-background text-sm text-foreground', className)}
      key={key} onToggle={event => setOpenScope(event.currentTarget.open ? key : undefined)}>
      <summary className="cursor-pointer rounded-xl px-4 py-3 focus-visible:outline-2 focus-visible:outline-primary">
        <span className="ml-1 inline-flex flex-wrap items-center gap-2 align-middle">
          <SiWechat aria-hidden className="size-4 text-[#07c160]" />
          <span className="font-semibold">WeChat Native</span>
          <span className="text-xs text-muted-foreground">{expanded ? '管理' : '连接手机'}</span>
        </span>
      </summary>
      {expanded && <div className="border-t border-border p-4"><WechatNative setup /></div>}
    </details>
  )
}

function PolicyHelp() {
  return (
    <details className={caption}>
      <summary className="cursor-pointer font-medium text-foreground">好友可以用哪些工具？</summary>
      <p className="mt-1.5">可选{Object.values(tools).join('、')}。</p>
      <p className="mt-1">手动创建时，请在 Hermes「智能体」中新建独立档案，至少勾选一项上述工具。全选或全部取消会恢复默认工具集。请关闭外部插件、钩子和其他连接。</p>
      <p className="mt-1">使用主智能体的模型账户时，将提供方和模型设为继承启动智能体，再勾选「与主智能体共享密钥和账户」。每位好友的会话和记忆独立。</p>
      <p className="mt-1">禁止终端、文件工具、代码执行、电脑控制、定时任务、连接管理、任务委派和浏览器操作。</p>
      <p className="mt-1">如需知识库等 MCP 服务，请先在该智能体中配置远程服务，使用专属凭据，再回到这里逐项放行。未放行或配置发生变化时，该智能体会暂停微信访问。</p>
    </details>
  )
}

function ProfilePermissions({ agent, onReady, onSaving }: {
  agent: string
  onReady: (ready: boolean) => void
  onSaving: (saving: boolean) => void
}) {
  const [info, setInfo] = useState<Permissions>()
  const [confirm, setConfirm] = useState<Server>()
  const [error, setError] = useState('')
  const [pending, setPending] = useState(true)
  const sequence = useRef(0)
  const writing = useRef(false)

  const check = useCallback(async (server?: Server) => {
    if (writing.current) return
    const current = ++sequence.current
    if (server) {
      writing.current = true
      onSaving(true)
    }
    onReady(false)
    setError('')
    setPending(true)
    setConfirm(undefined)
    try {
      const next = server
        ? await pluginRest<Permissions>(plugin, '/permissions/mcp', {
            method: 'POST', body: { agent, server: server.name, fingerprint: server.fingerprint, approved: !server.approved }
          })
        : await pluginRest<Permissions>(plugin, '/permissions?agent=' + encodeURIComponent(agent))
      if (sequence.current !== current) return
      if (!Array.isArray(next.mcp) || !Array.isArray(next.tools)) throw new Error()
      setInfo(next)
      onReady(next.ready === true)
    } catch {
      if (sequence.current !== current) return
      // Never retry a decision after a timeout or display the previous fingerprint as current.
      setInfo(undefined)
      setError(server ? '未确认操作结果，请重新检查服务配置与放行状态。' : '检查失败，请核对智能体是否仍存在并属于当前账号。')
    } finally {
      if (sequence.current === current) {
        setPending(false)
        if (server) {
          writing.current = false
          onSaving(false)
        }
      }
    }
  }, [agent, onReady, onSaving])

  useEffect(() => {
    void check()
    return () => { sequence.current++ }
  }, [check])

  return (
    <div className="grid min-w-0 gap-2 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span aria-live="polite" className={info?.ready && !pending ? 'text-emerald-700 dark:text-emerald-400' : 'text-muted-foreground'}>
          {pending ? '正在核对权限…' : info?.ready ? '已通过权限检查' : '权限检查未通过'}
        </span>
        <Button disabled={pending} onClick={() => void check()} size="xs" type="button" variant="ghost">
          <RefreshCw aria-hidden /> 重新检查
        </Button>
      </div>
      {error && <p className="text-destructive" role="alert">{error}</p>}
      {info && (
        <>
          {!info.ready && info.message && <p className="break-words leading-5 text-destructive">{info.message}</p>}
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-muted-foreground">内置工具</span>
            {info.tools.length === 0 && <span>未选择</span>}
            {info.tools.map(tool => (
              <span className="rounded-md border border-border bg-background px-2 py-1" key={tool} title={tool}>
                {tools[tool] || tool}
              </span>
            ))}
          </div>
          <p className={caption}>MCP 服务 · {info.mcp.length ? '已放行 ' + info.mcp.filter(s => s.approved).length + ' / ' + info.mcp.length : '未配置'}</p>
          {info.mcp.length > 0 && (
            <div className="min-w-0 divide-y divide-border rounded-lg bg-background px-2.5">
              {info.mcp.map(server => (
                <div className="min-w-0 py-2" key={server.name}>
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <div className="min-w-0 flex-1 basis-32 break-all leading-5">
                      <bdi className="font-medium">{server.name}</bdi>
                      <span className="ml-2 text-muted-foreground">{server.approved ? '已放行' : server.eligible ? '待放行' : '不可放行'}</span>
                      {server.host && <bdi className="block text-muted-foreground" dir="ltr">{server.host}</bdi>}
                      {server.reason && <p className="text-destructive">{server.reason}</p>}
                      {server.insecure_lan && <p className="text-destructive">此服务通过 HTTP 明文传输凭据，仅在可信内网放行。</p>}
                    </div>
                    {(server.eligible || server.approved) && confirm !== server && (
                      <Button aria-label={(server.approved ? '撤销放行 ' : '放行 ') + server.name}
                        disabled={pending} onClick={() => setConfirm(server)} size="sm" type="button" variant="outline">
                        {server.approved ? '撤销放行' : '放行'}
                      </Button>
                    )}
                  </div>
                  {confirm === server && (
                    <div className="mt-2 grid gap-2 leading-5">
                      <p className="break-all text-muted-foreground">配置指纹 <code>{server.fingerprint.slice(0, 16)}</code></p>
                      <p>{server.approved ? '撤销后，请在智能体中移除该服务或重新放行，才能继续微信访问。' :
                        '该智能体将能调用服务提供的工具。请先在 Hermes 核对服务地址和可访问的数据，确认适合此好友。'}</p>
                      <div className="flex flex-wrap justify-end gap-2">
                        <Button onClick={() => setConfirm(undefined)} size="sm" type="button" variant="ghost">取消操作</Button>
                        <Button onClick={() => void check(server)} size="sm" type="button" variant={server.approved ? 'destructive' : 'default'}>
                          {server.approved ? '确认撤销放行' : '确认放行'}
                        </Button>
                      </div>
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
          <p className={caption}>MCP 放行独立保存，从后续请求生效。修改服务配置后需重新放行。</p>
        </>
      )}
      <PolicyHelp />
    </div>
  )
}

function Identity({ friend }: { friend: Friend }) {
  const name = [friend.remark, friend.nickname].filter((s, i, a) => s && a.indexOf(s) === i).join(' · ')
  return (
    <div className="min-w-0 flex-1 basis-36">
      {name && <div className="truncate text-sm font-medium"><bdi>{name}</bdi></div>}
      <bdi className="block select-text break-all font-mono text-xs text-muted-foreground" dir="ltr">{friend.wxid}</bdi>
    </div>
  )
}

type PairingStatus = {
  paired: boolean
  endpoint: string
  account_id: string
  managed: boolean
  enabled: boolean
  restart_required: boolean
  restart_started?: boolean
}

type PairAction = 'connect' | 'disconnect' | 'switch' | 'restart'
type PairBody = { address: string; token: string } | { enabled: boolean }

const pairingPath = '/api/plugins/wechat_native/pairing'

const pairingErrors: Record<string, string> = {
  invalid_address: '请填写手机 App 显示的局域网地址。',
  invalid_token: '配对 Token 无效或已用过。请在手机 App 里生成新的 Token。',
  pin_mismatch: '地址与配对 Token 不匹配。请重新复制同一台手机的地址和 Token。',
  unreachable: '无法连接到手机。请确认 Hermes 和手机在同一个局域网，且手机服务已启动。',
  unsupported: '手机端不支持此配对。请检查手机地址和 App 版本。',
  wechat_not_ready: '手机微信尚未就绪。请确认手机 App 和微信已启动。',
  already_paired: '手机已有连接。请核对当前绑定，再决定是否更换。',
  legacy_pairing: '当前为手动配对，请按原方式管理。',
  binding_mismatch: '手机微信账号与当前绑定不一致。请核对手机和账号。',
  disabled: '此部署已禁用 WeChat Native，请先检查服务配置。',
  pair_limit: '手机已绑定两台 Hermes，请先在不用的那台上解除绑定。',
  not_paused: '连接状态已变化，请刷新后再试。',
  forbidden: '手机已取消授权，请重新配对。',
  expired_cert: '配对证书已过期，请重新配对。',
  other_active: '另一台 Hermes 正在接收消息，请先在那里关闭消息平台。',
  rate_limited: '配对尝试过于频繁，请稍后再试。',
  unsafe_storage: '无法安全保存或读取配对凭据。请检查 Hermes 数据目录的属主和权限。',
  busy: '已有配对操作正在处理。请稍等片刻，再刷新配对状态。',
  dependency_missing: '当前 Hermes 镜像缺少配对组件。请升级 Docker-Hermes。',
  invalid_response: '无法验证手机返回的配对信息。请先刷新并核对两端的绑定状态。',
  pairing_unavailable: 'Hermes 暂时无法完成配对。请先刷新配对状态。若仍异常，请检查 Hermes 服务。',
  invalid_request: 'Hermes 无法处理这次配对请求。请刷新页面并核对 WebUI 和服务的版本。'
}

function pairingError(error: unknown, fallback: string) {
  // Never surface a raw transport exception or arbitrary details. The
  // request body carries a one-use secret, even when the backend is older.
  const raw = error instanceof Error && 'body' in error ? error.body : undefined
  if (typeof raw === 'string') {
    try {
      const { detail } = JSON.parse(raw)
      if (typeof detail === 'string' && Object.hasOwn(pairingErrors, detail)) return pairingErrors[detail]
    } catch { /* fall back to local copy */ }
  }
  return fallback
}

function readStatus(value: PairingStatus): PairingStatus {
  if (!value || typeof value.paired !== 'boolean' || typeof value.managed !== 'boolean' ||
      typeof value.restart_required !== 'boolean' || typeof value.enabled !== 'boolean' || typeof value.endpoint !== 'string' ||
      typeof value.account_id !== 'string') throw new Error()
  return value
}

function currentTargetKey(connectionId: string) {
  const target = $connectionsRegistry.get()?.connections.find(connection => connection.id === connectionId)
  return target ? connectionTargetKey(target) : ''
}

// The settings owner and the focused chat can refer to different backends.
// Keep this panel and its secrets scoped to the same default profile.
export default function WechatNative({ setup = false }: { setup?: boolean }) {
  const settings = useStore($settingsScopeProfile)
  const pinned = useSettingsOwner()
  const focused = useStore($focusedAgentOwner)
  const ambient = useStore($apiRequestScope)
  const registry = useStore($connectionsRegistry)
  const route = focused?.connectionId || ambient.connectionId || null
  const connection = route || 'local'
  const target = registry?.connections.find(entry => entry.id === connection)
  const targetKey = target ? connectionTargetKey(target) : ''
  if ((pinned?.profile || settings) !== 'default' || (focused?.profile || ambient.profile || 'default') !== 'default' ||
      (pinned?.connectionId || ambient.connectionId || 'local') !== connection) {
    return <p className="mt-4 text-xs text-muted-foreground">请在同一连接的主智能体下配置微信。</p>
  }
  return <PairingPanel key={JSON.stringify([route, targetKey])} route={route} setup={setup} targetKey={targetKey} />
}

function PairingPanel({ route, setup, targetKey }: { route: string | null; setup: boolean; targetKey: string }) {
  const formId = useId()
  const addressInput = useRef<HTMLInputElement>(null)
  const tokenInput = useRef<HTMLInputElement>(null)
  const generation = useRef(0)
  const running = useRef(false)
  const [status, setStatus] = useState<PairingStatus>()
  const [loading, setLoading] = useState(true)
  const [unavailable, setUnavailable] = useState(false)
  const [busy, setBusy] = useState<PairAction>()
  const [updating, setUpdating] = useState(false)
  const [intent, setIntent] = useState<'replace' | 'disconnect'>()
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const gatewayRestarting = useStore($gatewayRestarting)

  const stillTargeted = useCallback(() => {
    const focus = $focusedAgentOwner.get()
    const ambient = $apiRequestScope.get()
    return (focus?.profile || ambient.profile || 'default') === 'default' &&
      (focus?.connectionId || ambient.connectionId || null) === route &&
      currentTargetKey(route || 'local') === targetKey
  }, [route, targetKey])

  const requestStatus = useCallback(async (path = '', body?: object) => {
    if (!stillTargeted()) throw new Error()
    const owner: ResolvedOwner = { connectionId: route, profile: 'default' }
    return readStatus(await hermesApiAs<PairingStatus>(owner, {
      path: pairingPath + path + '?profile=default',
      method: body === undefined ? 'GET' : 'POST', body, timeoutMs: body === undefined ? 6000 : 25000
    }))
  }, [route, stillTargeted])

  const refresh = useCallback(async () => {
    if (running.current) return
    const current = ++generation.current
    setLoading(true)
    setError('')
    try {
      const next = await requestStatus()
      if (generation.current !== current || !stillTargeted()) return
      setStatus(next)
      setUnavailable(false)
    } catch (err) {
      if (generation.current !== current || !stillTargeted()) return
      setError(pairingError(err, ''))
      setUnavailable(true)
    } finally {
      if (generation.current === current) setLoading(false)
    }
  }, [requestStatus, stillTargeted])

  useEffect(() => {
    void refresh()
    return () => { generation.current++ }
  }, [refresh])

  // Never repeat a credential operation while waiting for the gateway.
  useEffect(() => {
    if (!status?.restart_required || !status.enabled || unavailable || busy || intent) return
    let remaining = 8
    const current = generation.current
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      if (running.current || current !== generation.current) return
      try {
        const next = await requestStatus()
        if (!remaining || current !== generation.current || running.current || !stillTargeted()) return
        if (!next.restart_required) {
          setStatus(next)
          setNotice('消息网关已就绪。')
          return
        }
      } catch { /* Keep the manual refresh available. */ }
      if (--remaining > 0 && current === generation.current) timer = setTimeout(poll, 1500)
    }
    timer = setTimeout(poll, 1500)
    return () => { remaining = 0; clearTimeout(timer) }
  }, [status, unavailable, busy, intent, requestStatus, stillTargeted])

  async function change(action: PairAction, body?: PairBody) {
    if (running.current || loading || updating || !stillTargeted() || (action === 'restart' && gatewayRestarting)) return
    const current = generation.current
    const scope = route ? { connectionId: route, profile: 'default' } : 'default'
    const currentTarget = () => generation.current === current && stillTargeted()
    const success = (next: PairingStatus) => !next.paired ? '已解除绑定。' : !next.enabled ? '微信消息平台已暂停，绑定和管理员设置已保留。' :
      action === 'switch' ? '微信消息平台已启用。' : '配对成功。请在下方选择或核对管理员。'
    running.current = true
    setBusy(action)
    setNotice('')
    setError('')
    try {
      if (action === 'restart') {
        // Use the native confirmation. A shared Gateway may be serving other agents.
        if (!await runGatewayRestart(scope, { confirm: true }) || !currentTarget()) return
      } else {
        const next = await requestStatus('/' + action, body ?? {})
        if (!currentTarget()) return
        setStatus(next)
        setUnavailable(false)
        setIntent(undefined)
        if (!next.restart_started) {
          if (!next.restart_required) setNotice(success(next))
          return
        }
        // Observe the backend's safe restart without spawning a second one.
        setNotice('绑定已保存，正在等待消息网关恢复…')
        if (!await watchGatewayRestartOutcome(scope) || !currentTarget()) {
          if (currentTarget()) setNotice('绑定已保存。消息网关恢复后，请刷新状态。')
          return
        }
      }
      const next = await requestStatus()
      if (!currentTarget()) return
      setStatus(next)
      setUnavailable(false)
      setNotice(next.restart_required ? '绑定已保存，请稍后刷新状态。' : success(next))
    } catch (err) {
      if (!currentTarget()) return
      setError(pairingError(err, '暂时无法确认结果。请核对手机状态和局域网连接。'))
      // A request can commit before its response is lost. Read status, never
      // submit a second mutation or reuse a Token automatically.
      if (action !== 'restart') {
        try {
          const latest = await requestStatus()
          if (currentTarget()) {
            setStatus(latest)
            setUnavailable(false)
          }
        } catch { /* leave the last verified status and let the user refresh */ }
      }
    } finally {
      running.current = false
      if (currentTarget()) setBusy(undefined)
    }
  }

  function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (running.current || loading || !stillTargeted() || !tokenInput.current || !addressInput.current) return
    const token = tokenInput.current.value.trim()
    const address = addressInput.current.value.trim()
    // Keep the Token out of React state, caches, URL parameters and storage.
    tokenInput.current.value = ''
    if (address && token) void change('connect', { address, token })
  }

  const showForm = status && ((!status.paired && !status.restart_required) || intent === 'replace') && !unavailable
  const managed = status?.paired && status.managed
  const blocked = loading || Boolean(busy) || updating
  const showManager = busy === undefined && intent === undefined && !status?.restart_required &&
    ((status?.paired && (status.enabled || !status.managed)) || (!setup && unavailable))

  return (
    <>
      <section aria-label="微信连接" className={cn('min-w-0 text-sm text-foreground', !setup && 'mt-5 rounded-xl border border-border bg-background p-4')}>
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Link2 aria-hidden className="size-4 text-primary" />
          <h4 className="mr-auto font-semibold">微信连接</h4>
          <span aria-live="polite" className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
            <StatusDot tone={status?.restart_required ? 'warn' : status?.paired && (!status.managed || status.enabled) ? 'good' : 'muted'} />
            {loading && !status ? '正在检查…' : unavailable ? '状态不可用' : status?.restart_required ? '等待网关应用' :
              status?.paired ? (status.managed && !status.enabled ? '已暂停' : '已配对') : '未连接'}
          </span>
          <Button aria-label="刷新配对状态" disabled={blocked} onClick={() => void refresh()}
            size="icon-xs" type="button" variant="ghost">
            <RefreshCw aria-hidden className={loading ? 'animate-spin' : undefined} />
          </Button>
        </div>
        {unavailable && !error && (
          <p className={'mt-2 ' + caption}>暂时无法读取配对状态。请确认 Hermes 已安装支持 App 配对的 WeChat Native 版本。</p>
        )}
        {status?.paired && !unavailable && (
          <div className="mt-3 grid gap-2 rounded-lg bg-muted/40 p-3 text-xs sm:grid-cols-2">
            <div className="min-w-0"><p className={caption}>手机地址</p><bdi className="block break-all font-mono">{status.endpoint || '未提供'}</bdi></div>
            <div className="min-w-0"><p className={caption}>微信绑定标识</p><bdi className="block break-all font-mono">{status.account_id || '由手机确认'}</bdi></div>
          </div>
        )}
        {managed && !unavailable && intent === undefined && (
          <>
            <div className="mt-3 flex items-center justify-between gap-2 rounded-lg border border-border p-3">
              <div className="min-w-0">
                <label className="text-xs font-medium" htmlFor={formId + '-switch'}>启用消息平台</label>
                <p className={caption}>关闭后暂停微信收发和定时投递，保留绑定与管理员设置。</p>
              </div>
              <Switch checked={status?.enabled === true} disabled={blocked} id={formId + '-switch'}
                onCheckedChange={enabled => void change('switch', { enabled })} size="xs" />
            </div>
            <div className="mt-3 flex flex-wrap gap-2">
              <Button disabled={blocked} onClick={() => setIntent('replace')} size="sm" type="button" variant="outline">重新配对</Button>
              <Button disabled={blocked} onClick={() => setIntent('disconnect')} size="sm" type="button" variant="ghost">解除绑定</Button>
            </div>
          </>
        )}
        {status?.paired && !status.managed && !unavailable && <p className={'mt-2 ' + caption}>当前为手动配对。该连接仍可继续使用。</p>}
        {intent === 'disconnect' && (
          <div className="mt-3 grid gap-2 rounded-lg bg-muted/50 p-3">
            <p className={caption}>解绑后此 Hermes 将停止收发微信。Hermes 已有会话和智能体会保留。</p>
            <div className="flex flex-wrap justify-end gap-2">
              <Button disabled={blocked} onClick={() => setIntent(undefined)} size="sm" type="button" variant="ghost">取消</Button>
              <Button disabled={blocked} loading={busy === 'disconnect'} onClick={() => void change('disconnect')}
                size="sm" type="button" variant="destructive">确认解绑</Button>
            </div>
          </div>
        )}
        {showForm && (
          <form autoComplete="off" className="mt-3 grid gap-3" onSubmit={connect}>
            <p className={caption}>{intent === 'replace'
              ? '新连接会替换此 Hermes 的现有绑定。若更换微信账号，需重新核对管理员和好友授权。'
              : '打开手机 App，点「生成配对 Token」，再填写下方信息。'}</p>
            <div className="grid min-w-0 gap-2 sm:grid-cols-2">
              <label className="grid min-w-0 gap-1.5 font-medium" htmlFor={formId + '-address'}>
                手机地址
                <Input id={formId + '-address'} className="w-full min-w-0 font-mono" dir="ltr" disabled={blocked}
                  maxLength={64} placeholder="从手机 App 复制地址" ref={addressInput} required type="text" />
              </label>
              <label className="grid min-w-0 gap-1.5 font-medium" htmlFor={formId + '-token'}>
                一次性配对 Token
                <Input id={formId + '-token'} className="w-full min-w-0 font-mono" dir="ltr" disabled={blocked}
                  maxLength={200} placeholder="从手机 App 粘贴" ref={tokenInput} required type="password" />
              </label>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className={caption}>Token 5 分钟内有效，只能使用一次。</p>
              <div className="ml-auto flex flex-wrap gap-2">
                {intent === 'replace' && <Button disabled={blocked} onClick={() => setIntent(undefined)} type="button" variant="ghost">取消</Button>}
                <Button disabled={blocked} loading={busy === 'connect'} type="submit">
                  {intent === 'replace' ? '确认重新配对' : '连接微信'}
                </Button>
              </div>
            </div>
          </form>
        )}
        {status?.restart_required && !unavailable && (
          <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg bg-muted/50 px-3 py-2">
            <p className={'mr-auto ' + caption}>正在等待网关应用设置。若一直未生效，可重启网关，共享渠道会短暂断开。</p>
            <Button disabled={blocked || gatewayRestarting} loading={busy === 'restart'} onClick={() => void change('restart')}
              size="sm" type="button" variant="outline">重启消息网关</Button>
          </div>
        )}
        {error && <p className="mt-3 text-xs text-destructive" role="alert">{error}</p>}
        {notice && <p className="mt-3 text-xs text-primary" role="status">{notice}</p>}
      </section>
      <UpdatePanel route={route} stillTargeted={stillTargeted} onChanging={setUpdating}
        blocked={loading || Boolean(busy || intent) || gatewayRestarting} />
      {showManager && (
        <>
          <Manager key={status?.account_id || 'legacy'} route={route} stillTargeted={stillTargeted} />
          {!loading && <DeliveryPanel key={JSON.stringify([status?.endpoint, status?.account_id])}
            route={route} stillTargeted={stillTargeted} />}
          {!loading && status?.paired && !unavailable && (
            <OwnerMcpPanel key={'owner-mcp:' + status.account_id} route={route} stillTargeted={stillTargeted} />
          )}
          <ProgressPanel key={'progress:' + (status?.account_id || 'legacy')} route={route} stillTargeted={stillTargeted} />
        </>
      )}
    </>
  )
}

type UpdateStatus = {
  current: string
  builtin: string
  previous?: string
  available?: string
  revision?: string
  running?: string
  restart_started?: boolean
  state: 'current' | 'available' | 'image_required' | 'pending' | 'staged' | 'rolled_back' | 'disabled'
  message?: string
}
type UpdateAction = 'status' | 'check' | 'install' | 'rollback' | 'restart'
const versionNumber = /^\d+\.\d+\.\d+$/

function readUpdate(value: UpdateStatus): UpdateStatus {
  const version = (s: unknown) => typeof s === 'string' && versionNumber.test(s)
  if (!version(value?.current) || !version(value.builtin) ||
      !['current', 'available', 'image_required', 'pending', 'staged', 'rolled_back', 'disabled'].includes(value.state) ||
      [value.previous, value.available, value.running].some(s => s != null && s !== '' && !version(s)) ||
      (value.message != null && typeof value.message !== 'string') ||
      (value.restart_started != null && typeof value.restart_started !== 'boolean') ||
      (value.state === 'available' && (!version(value.available) || typeof value.revision !== 'string' ||
        !/^[a-f0-9]{40}$/.test(value.revision)))) throw new Error()
  return value
}

function updateError(error: unknown) {
  if (error instanceof Error && 'body' in error && typeof error.body === 'string') {
    try {
      const { detail } = JSON.parse(error.body)
      if (detail === 'not_owner') return '请使用本人的默认智能体管理微信插件。'
      // The updater emits short Chinese messages. Never echo an exception, an archive or the whole response.
      if (typeof detail === 'string' && detail.length <= 240 && /[\u4e00-\u9fff]/.test(detail)) return detail
    } catch { /* The connection can drop while the gateway restarts. */ }
  }
  return '暂时无法确认插件状态。请稍后刷新。'
}

function UpdatePanel({ route, stillTargeted, blocked, onChanging }: {
  route: string | null; stillTargeted: () => boolean; blocked: boolean; onChanging: (busy: boolean) => void
}) {
  const [view, setView] = useState<UpdateStatus>()
  const [action, setAction] = useState<UpdateAction>()
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const generation = useRef(0)
  const lock = useRef(false)
  const request = useCallback(async (method: Exclude<UpdateAction, 'restart'>, body?: object) => {
    if (!stillTargeted()) throw new Error()
    return readUpdate(await hermesApiAs<UpdateStatus>({ connectionId: route, profile: 'default' }, {
      path: '/api/plugins/wechat_native/updates/' + method + '?profile=default',
      method: method === 'status' ? 'GET' : 'POST', body, timeoutMs: method === 'status' ? 6000 : 60000
    }))
  }, [route, stillTargeted])

  // Opening the platform reads only local state. The remote check always needs a click.
  const refresh = useCallback(async () => {
    if (lock.current) return
    const key = ++generation.current
    const accepts = () => key === generation.current && stillTargeted()
    setAction('status')
    setNotice('')
    setError('')
    try {
      const next = await request('status')
      if (accepts()) setView(next)
    } catch (err) {
      if (accepts()) {
        setView(undefined)
        setError(updateError(err))
      }
    } finally {
      if (accepts()) setAction(undefined)
    }
  }, [request, stillTargeted])

  useEffect(() => {
    void refresh()
    return () => { generation.current++ }
  }, [refresh])

  async function change(kind: Exclude<UpdateAction, 'status'>) {
    if (blocked || action || lock.current || !view || !stillTargeted()) return
    const key = ++generation.current
    const accepts = () => key === generation.current && stillTargeted()
    const scope = route ? { connectionId: route, profile: 'default' } : 'default'
    const expected = view.current
    const target = kind === 'install' ? view.available : kind === 'rollback' ? view.previous : view.current
    if (!target || (kind === 'install' && view.state !== 'available')) return
    lock.current = true
    onChanging(kind !== 'check')
    setAction(kind)
    setNotice('')
    setError('')
    try {
      const next = kind === 'restart' ? view : await request(kind,
        kind === 'check' ? {} : kind === 'rollback' ? { expected } : { expected, revision: view.revision })
      if (!accepts()) return
      setView(next)
      if (kind === 'check') {
        if (next.state === 'current' && !next.message) setNotice('已是最新版本。')
        return
      }
      if (next.state === 'image_required' || next.state === 'disabled') return
      if (next.current !== target) {
        setError('插件版本已改变，请核对当前版本。')
        return
      }
      if (next.state === 'staged') {
        setNotice('版本已暂存，消息网关下次启用时生效。')
        return
      }
      if (next.state === 'pending') {
        setAction('restart')
        // A restart request is not evidence that the new plugin loaded.
        if (kind !== 'restart' && next.restart_started) await watchGatewayRestartOutcome(scope)
        else if (!await runGatewayRestart(scope)) {
          if (accepts()) setError('网关尚未完成重启。可稍后重新应用或回滚。')
          return
        }
      }
      for (let attempt = 0; attempt < 15 && accepts(); attempt++) {
        if (attempt) await new Promise(resolve => setTimeout(resolve, 1500))
        if (!accepts()) return
        let active: UpdateStatus
        try { active = await request('status') } catch { continue }
        if (!accepts()) return
        setView(active)
        if (active.current !== target) {
          setError(active.state === 'rolled_back' ? '新版未能启动，插件已自动回退。' : '插件版本已改变，请核对当前版本。')
          return
        }
        if (active.running === target && active.state !== 'pending') {
          setNotice(kind === 'rollback' ? '已回滚，当前运行 v' + target + '。' : '插件 v' + target + ' 已生效。')
          return
        }
      }
      if (accepts()) setError('尚未确认新版本运行。请刷新状态，必要时回滚。')
    } catch (err) {
      if (!accepts()) return
      setError(updateError(err))
      // A broken response can follow a successful switch. Only read back, never repeat a mutation.
      if (kind !== 'check' || view.state === 'available') {
        try {
          const latest = await request('status')
          if (accepts()) setView(latest)
        } catch { if (accepts()) setView(undefined) }
      }
    } finally {
      if (accepts()) {
        lock.current = false
        onChanging(false)
        setAction(undefined)
      }
    }
  }

  const busy = blocked || Boolean(action)
  const candidate = view?.state === 'available'
  const pending = view?.state === 'pending'
  const staged = view?.state === 'staged'
  const imageRequired = view?.state === 'image_required'
  const progress = action && {
    status: '正在读取本地版本…', check: '正在检查更新和兼容性…', install: '正在下载并校验插件…',
    rollback: '正在恢复上一版…', restart: '正在等待网关加载插件…'
  }[action]
  return (
    <section aria-label="微信插件" className="mt-5 grid min-w-0 gap-3 rounded-xl border border-border bg-background p-4 text-sm text-foreground">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <h4 className="font-semibold">微信插件</h4>
        {view && <span className="rounded bg-muted px-2 py-0.5 font-mono text-xs">v{view.current}</span>}
        <div className="ml-auto flex flex-wrap items-center gap-1.5">
          {view && view.state !== 'disabled' && !pending && (
            <Button disabled={busy} loading={action === 'check'} onClick={() => void change('check')}
              size="sm" type="button" variant="outline">检查更新</Button>
          )}
          <Button aria-label="刷新插件状态" disabled={busy} onClick={() => void refresh()}
            size="icon-xs" type="button" variant="ghost">
            <RefreshCw aria-hidden className={action === 'status' ? 'animate-spin' : undefined} />
          </Button>
        </div>
      </div>
      {view && <div className={'flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1 ' + caption}>
        <span className="inline-flex items-center gap-1.5">
          <StatusDot tone={pending ? 'warn' : view.running === view.current ? 'good' : 'muted'} />
          {view.running ? '运行中 v' + view.running : '尚未确认运行版本'}
        </span>
        <span>镜像内置 v{view.builtin}</span>
      </div>}
      {view && candidate && <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-muted/50 p-3">
        <p className="text-xs">可升级至 v{view.available} <code className="ml-1 text-muted-foreground">{view.revision?.slice(0, 8)}</code></p>
        <Button disabled={busy} loading={action === 'install'} onClick={() => void change('install')}
          size="sm" type="button">升级微信插件</Button>
      </div>}
      <div className="grid gap-1 text-xs empty:hidden" aria-live="polite">
        {imageRequired && !view?.message?.includes('本次需要更新 Docker 镜像') && <p className="font-medium">本次需要更新 Docker 镜像。</p>}
        {(pending || staged) && !action && !view?.message && <p>{pending ? '已切换插件，等待网关加载。' : '版本已暂存，消息网关下次启用时生效。'}</p>}
        {view?.state === 'disabled' && !view.message && <p>当前镜像未启用插件更新。</p>}
        {view?.message && !progress && <p className={caption}>{view.message}</p>}
        {progress && <p className={caption}>{progress}</p>}
        {notice && <p className="text-primary">{notice}</p>}
        {error && <p role="alert" className="text-destructive">{error}</p>}
        {(candidate || pending || staged || view?.previous) && <p className={caption}>{staged ? '网关当前未运行，启用后会加载暂存版本。微信配对和聊天记录会保留。' : '升级或回滚会短暂重启消息网关。微信配对和聊天记录会保留。'}</p>}
      </div>
      {view && (pending || (view.previous && view.state !== 'disabled')) && <div className="flex flex-wrap items-center gap-2">
        {pending && <Button disabled={busy} onClick={() => void change('restart')}
          size="sm" type="button" variant="outline">重新应用插件</Button>}
        {view.previous && <Button disabled={busy} loading={action === 'rollback'} onClick={() => void change('rollback')}
          size="sm" type="button" variant="outline">回滚到 v{view.previous}</Button>}
      </div>}
    </section>
  )
}

const deliveryPolicyPath = '/api/plugins/wechat_native/delivery/policy?profile=default'
type DeliveryPolicy = { enabled: boolean; editable: boolean; binding_token: string }

function DeliveryPanel({ route, stillTargeted }: { route: string | null; stillTargeted: () => boolean }) {
  const id = useId()
  const [open, setOpen] = useState(false)
  const [snapshot, setSnapshot] = useState<DeliveryPolicy>()
  const [refresh, setRefresh] = useState(0)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const generation = useRef(0)
  const writing = useRef(false)

  const request = useCallback(async (body?: { binding_token: string; enabled: boolean }) => {
    if (!stillTargeted()) throw new Error()
    const next = await hermesApiAs<DeliveryPolicy>({ connectionId: route, profile: 'default' }, {
      path: deliveryPolicyPath, method: body ? 'POST' : 'GET', body, timeoutMs: 6000
    })
    if (!next || typeof next.enabled !== 'boolean' || typeof next.editable !== 'boolean' ||
        typeof next.binding_token !== 'string' || (next.editable ? !/^[a-f0-9]{64}$/.test(next.binding_token) : next.binding_token !== '')) {
      throw new Error()
    }
    return next
  }, [route, stillTargeted])

  useEffect(() => {
    if (!open) return
    const current = ++generation.current
    const accepts = () => generation.current === current && stillTargeted()
    void request().then(next => {
      if (accepts()) { setSnapshot(next); setError('') }
    }).catch(() => {
      if (accepts()) setError('无法读取投递设置。请确认微信已配对并已选择管理员。')
    })
    return () => { generation.current++ }
  }, [open, refresh, request, stillTargeted])

  async function save(enabled: boolean) {
    if (!snapshot?.editable || writing.current || !stillTargeted()) return
    const current = generation.current
    const accepts = () => generation.current === current && stillTargeted()
    writing.current = true
    setSaving(true)
    setError('')
    try {
      const next = await request({ binding_token: snapshot.binding_token, enabled })
      if (accepts()) setSnapshot(next)
    } catch {
      if (accepts()) {
        setSnapshot(undefined)
        setError('未能确认设置已保存。请刷新并核对当前绑定和设置。')
      }
    } finally {
      writing.current = false
      if (accepts()) setSaving(false)
    }
  }

  return (
    <details className="mt-5 min-w-0 rounded-xl border border-border bg-background text-sm text-foreground"
      onToggle={event => {
        const next = event.currentTarget.open
        if (!next) {
          generation.current++
          setSnapshot(undefined); setError(''); setSaving(false)
        }
        setOpen(next)
      }}>
      <summary className="cursor-pointer rounded-xl px-4 py-3 focus-visible:outline-2 focus-visible:outline-primary">
        <span className="ml-1 font-semibold">微信主动投递</span>
      </summary>
      {open && (
        <div className="grid min-w-0 gap-3 border-t border-border p-4">
          <div className="flex items-center justify-between gap-2">
            <div className="min-w-0">
              <label className="text-xs font-medium" htmlFor={id}>允许主动投递到好友和群</label>
              <p className={caption}>你本人在 Hermes 桌面端或网页版的默认智能体中可以直接发送消息或文件，也可以沿用对话中提到的收件人。</p>
            </div>
            <Switch checked={snapshot?.enabled === true} disabled={!snapshot?.editable || saving} id={id}
              onCheckedChange={enabled => void save(enabled)} size="xs" />
          </div>
          <p className={caption}>默认智能体的一次性或周期定时任务可自动投递结果，也可在满足条件时调用微信工具或 MCP 发送给不同好友和群，无需逐次确认。</p>
          <p className={caption}>管理员可以私聊机器人，也可以在未开启群智能体的群里 @ 机器人，给好友或其他群发消息、文件和原生提醒。其他群成员、好友和独立智能体无权代发。</p>
          <p className={caption}>手机 App 的「Hermes 配对」管理当前绑定的「主动外发授权」。关闭本页的投递开关后，只能发给管理员或文件传输助手。</p>
          {snapshot?.editable === false && <p className={caption}>此设置由服务环境固定。</p>}
          {!snapshot && !error && <p className={caption} role="status">正在读取…</p>}
          {error && (
            <div className="flex flex-wrap items-center gap-2">
              <p className="text-xs text-destructive" role="alert">{error}</p>
              <Button onClick={() => { setError(''); setRefresh(value => value + 1) }} size="sm" type="button" variant="outline">
                刷新投递设置
              </Button>
            </div>
          )}
        </div>
      )}
    </details>
  )
}

const ownerMcpPath = '/api/plugins/wechat_native/delivery/mcp?profile=default'
type OwnerMcpStatus = { enabled: boolean; binding_token: string }
type OwnerMcpProps = { route: string | null; stillTargeted: () => boolean }

function OwnerMcpPanel(props: OwnerMcpProps) {
  const [open, setOpen] = useState(false)
  return (
    <details className="mt-5 min-w-0 rounded-xl border border-border bg-background text-sm text-foreground"
      onToggle={event => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer rounded-xl px-4 py-3 focus-visible:outline-2 focus-visible:outline-primary">
        <span className="ml-1 font-semibold">独立 MCP 客户端</span>
      </summary>
      {open && <OwnerMcpSettings {...props} />}
    </details>
  )
}

function OwnerMcpSettings({ route, stillTargeted }: OwnerMcpProps) {
  const [snapshot, setSnapshot] = useState<OwnerMcpStatus>()
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const [issued, setIssued] = useState(false)
  const [visible, setVisible] = useState(false)
  const [notice, setNotice] = useState('')
  const input = useRef<HTMLInputElement>(null)
  const sequence = useRef(0)
  const writing = useRef(false)

  const load = useCallback(async (change?: { action: 'issue' | 'revoke'; binding_token: string }) => {
    if (!stillTargeted() || writing.current) return
    const current = ++sequence.current
    const accepts = () => sequence.current === current && stillTargeted()
    writing.current = Boolean(change)
    setBusy(true)
    setError('')
    setNotice('')
    setVisible(false)
    setIssued(false)
    if (input.current) input.current.value = ''
    try {
      const response = await hermesApiAs<OwnerMcpStatus & { token?: string }>({ connectionId: route, profile: 'default' }, {
        path: ownerMcpPath, method: change ? 'POST' : 'GET', body: change, timeoutMs: 6000
      })
      if (!accepts()) return
      const hex = /^[a-f0-9]{64}$/
      if (typeof response?.enabled !== 'boolean' || typeof response.binding_token !== 'string' ||
          !hex.test(response.binding_token) || (change && response.enabled !== (change.action === 'issue'))) throw new Error()
      if (change?.action === 'issue') {
        if (!input.current || typeof response.token !== 'string' || !hex.test(response.token)) throw new Error()
        // Keep this one-time value out of caches, React state, logs and persistent storage.
        input.current.value = response.token
        setIssued(true)
      }
      setSnapshot({ enabled: response.enabled, binding_token: response.binding_token })
    } catch {
      if (accepts()) {
        setSnapshot(undefined)
        setError(change ? '未能核实操作结果，请刷新凭据状态。' : '无法读取凭据状态，请检查当前配对与管理员。')
      }
    } finally {
      writing.current = false
      if (accepts()) setBusy(false)
    }
  }, [route, stillTargeted])

  useEffect(() => {
    const field = input.current
    void load()
    return () => {
      sequence.current++
      if (field) field.value = ''
    }
  }, [load])

  async function copy() {
    if (!stillTargeted() || !input.current?.value) return
    const current = sequence.current
    try {
      await navigator.clipboard.writeText(input.current.value)
      if (current === sequence.current && stillTargeted()) setNotice('已复制。请存入本人客户端的凭据库。')
    } catch {
      if (current === sequence.current && stillTargeted()) {
        setVisible(true)
        input.current?.select()
        setNotice('无法访问剪贴板，请手动复制。')
      }
    }
  }

  return (
    <div className="grid min-w-0 gap-3 border-t border-border p-4">
      <p className={caption}>Hermes 默认智能体已经内置微信工具。仅在你本人使用独立的标准 MCP 客户端时，才需要生成专用凭据。</p>
      <p className={caption}>持有凭据即可查找联系人、发微信、读写收藏和创建定时任务。仅将它配置给专用 stdio 服务进程的 <code>WN_MCP_OWNER_TOKEN</code>，请勿放入聊天、共享环境或其他智能体配置。</p>
      {snapshot && (
        <div className="flex flex-wrap items-center gap-2">
          <span className="mr-auto text-xs">{snapshot.enabled ? '已签发凭据' : '未签发凭据'}</span>
          <Button disabled={busy} onClick={() => void load({ action: 'issue', binding_token: snapshot.binding_token })}
            size="sm" type="button" variant="outline">{snapshot.enabled ? '更换凭据' : '生成凭据'}</Button>
          {snapshot.enabled && <Button disabled={busy} onClick={() => void load({ action: 'revoke', binding_token: snapshot.binding_token })}
            size="sm" type="button" variant="destructiveOutline">撤销凭据</Button>}
        </div>
      )}
      {snapshot?.enabled && <p className={caption}>更换或撤销后，旧凭据立即失效。Hermes 内置工具不受影响。</p>}
      <div hidden={!issued}>
        <p className={caption}>凭据只在本次生成后显示，关闭面板后无法再次查看。</p>
        <div className="mt-2 flex min-w-0 flex-wrap items-center gap-2">
          <Input aria-label="独立 MCP 凭据" className="min-w-0 flex-1 font-mono" readOnly ref={input}
            type={visible ? 'text' : 'password'} />
          <Button onClick={() => setVisible(value => !value)} size="sm" type="button" variant="ghost">{visible ? '隐藏' : '显示'}</Button>
          <Button onClick={() => void copy()} size="sm" type="button" variant="secondary">复制凭据</Button>
        </div>
        {notice && <p className={caption} role="status">{notice}</p>}
      </div>
      {busy && <p className={caption} role="status">正在处理…</p>}
      {error && <div className="flex flex-wrap items-center gap-2">
        <p className="text-xs text-destructive" role="alert">{error}</p>
        <Button disabled={busy} onClick={() => void load()} size="sm" type="button" variant="outline">刷新凭据状态</Button>
      </div>}
    </div>
  )
}

const progressPath = '/api/plugins/wechat_native/progress?profile=default'
const progressModes = [
  { value: 'off', label: '关闭', help: '只发送最终回复。' },
  { value: 'simple', label: '简洁模式', help: '等待超过设定时间时只提示一次。' },
  { value: 'smart', label: '智能模式', help: '长任务按实际阶段适量提示。' },
  { value: 'detailed', label: '详细模式', help: '提示主要阶段，相同阶段合并。' }
] as const
type ProgressMode = typeof progressModes[number]['value']
type ProgressSettings = {
  dm_mode: ProgressMode; group_mode: ProgressMode; delay_seconds: number; interval_seconds: number
  show_stage: boolean; quote_groups: boolean; typing: boolean
}
type ProgressStatus = {
  settings: ProgressSettings
  active: { chat_type: 'dm' | 'group'; stage: string; elapsed_seconds: number }[]
  typing_available: boolean
}
type ProgressDraft = Omit<ProgressSettings, 'delay_seconds' | 'interval_seconds'> & {
  delay_seconds: string; interval_seconds: string
}

function toProgressDraft(settings: ProgressSettings): ProgressDraft {
  return { ...settings, delay_seconds: String(settings.delay_seconds), interval_seconds: String(settings.interval_seconds) }
}

function within(value: number, min: number, max: number) {
  return Number.isInteger(value) && value >= min && value <= max
}

function readProgress(value: ProgressStatus): ProgressStatus {
  const s = value?.settings
  if (!s || !progressModes.some(mode => mode.value === s.dm_mode) ||
      !progressModes.some(mode => mode.value === s.group_mode) || !within(s.delay_seconds, 3, 120) ||
      !within(s.interval_seconds, 10, 300) || [s.show_stage, s.quote_groups, s.typing, value.typing_available]
        .some(flag => typeof flag !== 'boolean') || !Array.isArray(value.active)) throw new Error()
  const { dm_mode, group_mode, delay_seconds, interval_seconds, show_stage, quote_groups, typing } = s
  const active = value.active.filter(item => (item?.chat_type === 'dm' || item?.chat_type === 'group') &&
    typeof item.stage === 'string' && item.stage.length > 0 && item.stage.length <= 48 &&
    Number.isSafeInteger(item.elapsed_seconds) && item.elapsed_seconds >= 0)
  return { settings: { dm_mode, group_mode, delay_seconds, interval_seconds, show_stage, quote_groups, typing },
    typing_available: value.typing_available, active }
}

function ProgressPanel({ route, stillTargeted }: { route: string | null; stillTargeted: () => boolean }) {
  const id = useId()
  const [open, setOpen] = useState(false)
  const [view, setView] = useState<{ snapshot: ProgressStatus; draft: ProgressDraft }>()
  const [readError, setReadError] = useState(false)
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const writing = useRef(false)
  const generation = useRef(0)
  const mount = useRef(0)

  const request = useCallback(async (body?: ProgressSettings) => {
    if (!stillTargeted()) throw new Error()
    return readProgress(await hermesApiAs<ProgressStatus>({ connectionId: route, profile: 'default' }, {
      path: progressPath, method: body ? 'POST' : 'GET', body, timeoutMs: 6000
    }))
  }, [route, stillTargeted])

  const apply = useCallback((snapshot: ProgressStatus, saved = false) => {
    setView(previous => ({ snapshot, draft: saved || !previous ||
      JSON.stringify(previous.draft) === JSON.stringify(toProgressDraft(previous.snapshot.settings))
      ? toProgressDraft(snapshot.settings) : previous.draft }))
  }, [])

  useEffect(() => () => { mount.current++ }, [])

  useEffect(() => {
    if (!open) return
    let active = true
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      if (!active || !stillTargeted()) return
      const current = generation.current
      const accepts = () => active && current === generation.current && !writing.current && stillTargeted()
      if (!writing.current) {
        try {
          const next = await request()
          if (accepts()) { apply(next); setReadError(false) }
        } catch {
          if (accepts()) setReadError(true)
        }
      }
      if (active) timer = setTimeout(poll, 5000)
    }
    void poll()
    return () => { active = false; clearTimeout(timer) }
  }, [apply, open, request, stillTargeted])

  function edit<K extends keyof ProgressDraft>(key: K, value: ProgressDraft[K]) {
    setView(previous => previous && { ...previous, draft: { ...previous.draft, [key]: value } })
    setNotice('')
    setError('')
  }

  const draft = view?.draft
  const dirty = view && JSON.stringify(draft) !== JSON.stringify(toProgressDraft(view.snapshot.settings))
  const valid = draft && within(Number(draft.delay_seconds), 3, 120) && within(Number(draft.interval_seconds), 10, 300)

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!draft || !dirty || !valid || writing.current || !stillTargeted()) return
    const current = mount.current
    const accepts = () => current === mount.current && stillTargeted()
    writing.current = true
    generation.current++
    setSaving(true)
    setNotice('')
    setError('')
    try {
      const next = await request({ ...draft, delay_seconds: Number(draft.delay_seconds), interval_seconds: Number(draft.interval_seconds) })
      if (!accepts()) return
      apply(next, true)
      setReadError(false)
      setNotice('设置已保存。')
    } catch {
      if (accepts()) setError('暂时无法确认是否保存。请核对设置后再试。')
    } finally {
      writing.current = false
      if (accepts()) setSaving(false)
    }
  }

  const activeTasks = view?.snapshot.active ?? []
  return (
    <details className="mt-5 min-w-0 rounded-xl border border-border bg-background text-sm text-foreground"
      onToggle={event => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer rounded-xl px-4 py-3 focus-visible:outline-2 focus-visible:outline-primary">
        <span className="ml-1 inline-flex flex-wrap items-center gap-x-2 gap-y-1 align-middle">
          <span className="font-semibold">工作状态提示</span>
          <span className={caption}>管理微信等待提示并查看当前任务</span>
        </span>
      </summary>
      {open && (
        <div className="grid min-w-0 gap-4 border-t border-border p-4">
          <section aria-label="当前微信任务" className="min-w-0 rounded-lg bg-muted/40 px-3 py-2.5">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <h5 className="mr-auto text-xs font-semibold">当前任务</h5>
              <span aria-live="polite" className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
                <StatusDot tone={readError ? 'warn' : activeTasks.length ? 'good' : 'muted'} />
                {readError ? '暂时无法刷新' : !view ? '正在读取…' : activeTasks.length ? activeTasks.length + ' 项进行中' : '暂无进行中的微信任务'}
              </span>
            </div>
            {!readError && activeTasks.length > 0 && (
              <ul className="mt-1 max-h-44 divide-y divide-border overflow-auto" aria-label="任务列表">
                {activeTasks.map((task, index) => (
                  <li className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 py-2 text-xs" key={index}>
                    <span className="rounded border border-border bg-background px-1.5 py-0.5 text-muted-foreground">{task.chat_type === 'dm' ? '私聊' : '群聊'}</span>
                    <span className="min-w-0 flex-1 break-words font-medium">{task.stage}</span>
                    <span className="tabular-nums text-muted-foreground">{task.elapsed_seconds} 秒</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
          {!view && readError && <p className={caption} role="alert">暂时无法读取设置。请确认微信插件和 WebUI 已更新。</p>}
          {draft && view && (
            <form className="grid min-w-0 gap-3" onSubmit={save}>
              <fieldset className="grid min-w-0 gap-3" disabled={saving}>
                <div className="grid min-w-0 gap-3 sm:grid-cols-2">
                  {(['dm_mode', 'group_mode'] as const).map(field => (
                    <div className="grid min-w-0 gap-1" key={field}>
                      <label className="text-xs font-medium" htmlFor={id + '-' + field}>
                        {field === 'dm_mode' ? '私聊文字提示' : '群聊文字提示'}
                      </label>
                      <select aria-describedby={id + '-' + field + '-help'} className={selectClass} id={id + '-' + field}
                        onChange={e => edit(field, e.currentTarget.value as ProgressMode)} value={draft[field]}>
                        {progressModes.map(mode => <option key={mode.value} value={mode.value}>{mode.label}</option>)}
                      </select>
                      <p className={caption} id={id + '-' + field + '-help'}>{progressModes.find(mode => mode.value === draft[field])?.help}</p>
                    </div>
                  ))}
                  {([{ field: 'delay_seconds', label: '首次提示延迟（秒）', min: 3, max: 120 },
                    { field: 'interval_seconds', label: '后续最小间隔（秒）', min: 10, max: 300 }] as const)
                    .map(({ field, label, min, max }) => (
                      <label className="grid min-w-0 gap-1 text-xs font-medium" key={field}>
                        {label}
                        <Input className="w-full min-w-0 tabular-nums" min={min} max={max} required step={1} type="number"
                          onChange={e => edit(field, e.currentTarget.value)} value={draft[field]} />
                      </label>
                    ))}
                </div>
                <div className="divide-y divide-border rounded-lg border border-border px-3">
                  {([{ field: 'typing', label: '私聊原生「正在输入」', help: view.snapshot.typing_available
                    ? '息屏私聊会尝试短暂显示，持续时间由微信决定。' : '当前手机暂未提供原生输入提示，文字提示仍可用。' },
                  { field: 'show_stage', label: '显示具体任务类型', help: '例如「正在查询资料」。关闭时统一显示「正在处理」。' },
                  { field: 'quote_groups', label: '群聊引用原消息', help: '让群友知道提示对应哪一条 @。群聊仍遵守现有原群回复授权。' }] as const)
                    .map(({ field, label, help }) => (
                      <div className="flex min-w-0 items-center justify-between gap-3 py-2.5" key={field}>
                        <div className="min-w-0">
                          <label className="text-xs font-medium" htmlFor={id + '-' + field}>{label}</label>
                          <p className={caption} id={id + '-' + field + '-help'}>{help}</p>
                        </div>
                        <Switch aria-describedby={id + '-' + field + '-help'} checked={draft[field]} disabled={saving}
                          id={id + '-' + field} onCheckedChange={checked => edit(field, checked)} size="xs" />
                      </div>
                    ))}
                </div>
              </fieldset>
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <div className="mr-auto text-xs" aria-live="polite">
                  {error ? <p className="text-destructive" role="alert">{error}</p> : notice ?
                    <p className="text-primary">{notice}</p> : dirty ? <p className={caption}>有未保存的设置。</p> : null}
                </div>
                {dirty && (
                  <Button disabled={saving} onClick={() => { setView({ ...view, draft: toProgressDraft(view.snapshot.settings) }); setError(''); setNotice('') }}
                    size="sm" type="button" variant="ghost">还原</Button>
                )}
                <Button disabled={saving || !dirty || !valid} loading={saving} size="sm" type="submit">保存设置</Button>
              </div>
            </form>
          )}
        </div>
      )}
    </details>
  )
}

function Manager({ route, stillTargeted }: OwnerMcpProps) {
  const [state, setState] = useState<Snapshot>()
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<Friend[]>()
  const [edit, setEdit] = useState<Edit>()
  const [inspecting, setInspecting] = useState<string>()
  const [mcpSaving, setMcpSaving] = useState(false)
  const [groupSaving, setGroupSaving] = useState(false)
  const [ready, setReady] = useState(false)
  const [busy, setBusy] = useState<'loading' | 'saving' | 'searching'>()
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const generation = useRef(0)
  const saving = useRef(false)

  const refresh = useCallback(async (notice = '') => {
    const current = ++generation.current
    setBusy('loading')
    setError('')
    setNotice(notice)
    setEdit(undefined)
    setInspecting(undefined)
    setQuery('')
    setResults(undefined)
    try {
      const snapshot = await pluginRest<Snapshot>(plugin, '/state')
      if (current !== generation.current) return
      if (!Array.isArray(snapshot.bindings) || !Array.isArray(snapshot.profiles) ||
          (snapshot.rooms !== undefined && !Array.isArray(snapshot.rooms))) throw new Error()
      setState(snapshot)
    } catch {
      if (current === generation.current) {
        setState(undefined)
        setError('暂时无法读取授权列表，请检查扩展是否已启用、设备是否已完成配对。')
      }
    } finally {
      if (current === generation.current) setBusy(undefined)
    }
  }, [])

  useEffect(() => {
    void refresh()
    return () => { generation.current++ }
  }, [refresh])

  async function search() {
    const q = query.trim()
    if (busy || edit || !q || !state?.online) return
    const current = ++generation.current
    setBusy('searching')
    setResults(undefined)
    setNotice('')
    setError('')
    try {
      const { items } = await pluginRest<{ items: Contact[] }>(plugin, '/contacts', { method: 'POST', body: { q } })
      if (current !== generation.current) return
      setResults(items.filter(c => c.is_friend && c.target.type === 'contact' && c.target.id)
        .map(c => ({ wxid: c.target.id, nickname: c.nickname, remark: c.remark })))
    } catch {
      if (current === generation.current) setError('通讯录查询失败，请确认分身在线。')
    } finally {
      if (current === generation.current) setBusy(undefined)
    }
  }

  function begin(friend: Friend, kind: Edit['kind'], previous?: string) {
    setError('')
    setNotice('')
    setReady(false)
    setEdit({ friend, kind, previous, profile: previous || '' })
  }

  async function save() {
    if (!edit || !state || busy || saving.current || mcpSaving || (edit.kind === 'bind' && edit.profile && !ready)) return
    saving.current = true
    const current = ++generation.current
    const { friend, kind, profile } = edit
    const body = kind === 'bind' ? { wxid: friend.wxid, profile } : { wxid: friend.wxid }
    setBusy('saving')
    setError('')
    try {
      await pluginRest(plugin, '/' + kind, { method: 'POST', body, timeoutMs: 30000 })
      if (current !== generation.current) return
      // A new friend profile can reach the sidebar before its display name reaches the agent list.
      if (kind === 'bind' && stillTargeted()) refreshWechatProfiles()
      await refresh({ revoke: '已撤销该好友的访问权限。', bind: '已保存好友与智能体的绑定。', owner: '管理员已设置。' }[kind])
    } catch {
      if (current === generation.current) {
        // A timeout can follow a committed change. Reload before any further action.
        await refresh()
        setError('操作结果未确认，请核对授权列表和智能体占用情况。')
      }
    } finally {
      saving.current = false
    }
  }

  const bound = new Set(state?.bindings.map(b => b.wxid))
  const groupProfile = (p: string) => state?.reserved?.[p]?.endsWith('@chatroom') || state?.rooms?.some(r => r.profile === p)
  const reserved = new Set(['default', state?.profile, ...(state?.bindings ?? [])
    .filter(b => b.wxid !== edit?.friend.wxid).map(b => b.profile)])
  const profiles = state?.profiles.filter(p => {
    if (!p || reserved.has(p) || groupProfile(p)) return false
    return !state.available || state.available.includes(p) || edit?.previous === p ||
      (edit?.kind === 'bind' && state.reserved?.[p] === edit.friend.wxid)
  }) ?? []
  const candidates = state?.profiles.filter(p => p !== 'default' && p !== state.profile && !groupProfile(p) && (
    state.available?.includes(p) || state.bindings.some(b => b.profile === p) || Object.hasOwn(state.reserved ?? {}, p)
  )) ?? []
  const subject = state?.bindings.find(b => b.profile === inspecting)
  const applying = busy === 'saving'
  const cannotSave = Boolean(busy || mcpSaving || (edit && edit.kind !== 'revoke' && !state?.online)
    || (edit?.kind === 'bind' && (edit.profile === edit.previous
      || (edit.profile && (!profiles.includes(edit.profile) || !ready)))))

  return (
    <>
    <fieldset aria-label="微信好友授权" className="mt-5 min-w-0 rounded-xl border border-border bg-background p-4 text-sm text-foreground"
      disabled={groupSaving}>
      <div className="flex flex-wrap items-center gap-2">
        <ShieldCheck aria-hidden className="size-4 text-primary" />
        <h4 className="mr-auto font-semibold">{state && !state.admin ? '选择管理员' : '好友授权'}</h4>
        {state && (
          <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
            <span className={state.online ? 'size-2 rounded-full bg-emerald-500' : 'size-2 rounded-full bg-muted-foreground'} />
            {state.online ? '分身在线' : '分身离线'}
          </span>
        )}
        <Button aria-label="刷新授权列表" disabled={Boolean(busy || edit || mcpSaving)} onClick={() => void refresh()} size="icon-xs" type="button" variant="ghost">
          <RefreshCw aria-hidden className={busy === 'loading' ? 'animate-spin' : undefined} />
        </Button>
      </div>
      <div aria-live="polite" className={caption}>
        {!state && busy && <p className="mt-3">正在读取授权列表…</p>}
        {error && <p className="mt-3 text-destructive" role="alert">{error}</p>}
        {notice && <p className="mt-3 text-primary">{notice}</p>}
      </div>
      {state && (
        <>
          {state.sync_pending && <p role="status" className="mt-2 text-xs text-destructive">手机授权名单正在同步</p>}
          <p className={'mt-2 ' + caption}>
            {!state.admin ? '首次使用，请搜索并核对你本人的微信，设为唯一管理员。' :
              state.friends_enabled === false ? (state.rooms?.length ? '个人授权仅对管理员开放。已授权群独立运行。' : '当前仅管理员可私聊或在群里 @ 机器人。') :
                state.owner_dm_only ? '当前仅回复管理员私聊。' :
                  '管理员和已授权好友可私聊，也可在共同群聊中 @ 机器人。仅管理员可主动代发。'}
          </p>
          {state.admin && (
            <div className={row}>
              <Identity friend={{ wxid: state.admin, remark: '管理员' }} />
              <bdi className="break-all font-medium text-primary">{state.profile}</bdi>
            </div>
          )}
          {inspecting !== undefined ? (
            <div className="mt-3 grid min-w-0 gap-3 rounded-lg bg-muted/50 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h5 className="font-medium">工具与 MCP</h5>
                <Button disabled={mcpSaving} onClick={() => setInspecting(undefined)} size="sm" type="button" variant="ghost">返回好友列表</Button>
              </div>
              {candidates.length > 0 ? (
                <>
                  <select aria-label="检查好友智能体权限" className={selectClass} disabled={mcpSaving}
                    onChange={e => setInspecting(e.currentTarget.value)} value={inspecting}>
                    {candidates.map(p => <option key={p} value={p}>{p}</option>)}
                  </select>
                  {subject ? <Identity friend={subject} /> : (
                    <p className={caption}>这个智能体尚未绑定。可以先放行 MCP 服务，再单独授权好友。</p>
                  )}
                  <ProfilePermissions agent={inspecting} key={inspecting} onReady={setReady} onSaving={setMcpSaving} />
                </>
              ) : (
                <>
                  <p className={caption}>暂无好友智能体。请在 Hermes 中创建，或授权好友时选择自动创建。</p>
                  <PolicyHelp />
                </>
              )}
            </div>
          ) : !edit ? (
            <>
              <div className="mt-3 flex min-w-0 items-center gap-2">
                <Input
                  aria-label="搜索微信好友"
                  className="min-w-0 flex-1"
                  disabled={Boolean(busy) || !state.online}
                  maxLength={128}
                  onChange={e => { setQuery(e.currentTarget.value); setResults(undefined) }}
                  onKeyDown={e => {
                    if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                      e.preventDefault()
                      void search()
                    }
                  }}
                  placeholder="备注、昵称或 wxid"
                  type="search"
                  value={query}
                />
                <Button disabled={Boolean(busy) || !query.trim() || !state.online}
                  loading={busy === 'searching'} onClick={() => void search()} size="sm" type="button" variant="secondary">
                  <Search aria-hidden /> 搜索
                </Button>
              </div>
              {!state.online && <p className={'mt-2 ' + caption}>分身离线，暂时无法搜索好友或新增授权。</p>}
              {results && (
                <div className="mt-2 max-h-64 divide-y divide-border overflow-auto rounded-lg bg-muted/40 px-3">
                  {!results.length && <p className={'py-3 ' + caption}>未找到好友，试试完整的 wxid。</p>}
                  {results.map(friend => (
                    <div className={row} key={friend.wxid}>
                      <Identity friend={friend} />
                      {friend.wxid === state.admin || bound.has(friend.wxid) ? (
                        <span className={caption}>{friend.wxid === state.admin ? '管理员' : '已授权'}</span>
                      ) : (
                        <Button disabled={Boolean(busy)} onClick={() => begin(friend, state.admin ? 'bind' : 'owner')}
                          size="sm" type="button">{state.admin ? '授权' : '设为管理员'}</Button>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </>
          ) : (
            <div className="mt-3 grid min-w-0 gap-3 rounded-lg bg-muted/50 p-3">
              <div className="min-w-0"><Identity friend={edit.friend} /></div>
              {edit.kind === 'revoke' ? (
                <p className={caption}>撤销后，该好友将无法再通过个人授权使用机器人。已授权群仍对全群开放。</p>
              ) : edit.kind === 'owner' ? (
                <p className={caption}>管理员固定绑定主智能体 <code>default</code>。请核对微信号，确认后此绑定将锁定。</p>
              ) : (
                <>
                  <label className="grid min-w-0 gap-1.5 text-xs font-medium">
                    好友专属智能体
                    <select className={selectClass} disabled={Boolean(busy || mcpSaving)}
                      onChange={e => { setReady(false); setEdit({ ...edit, profile: e.currentTarget.value }) }} value={edit.profile}>
                      <option value="">自动创建独立智能体</option>
                      {profiles.map(p => <option key={p} value={p}>{p}</option>)}
                    </select>
                  </label>
                  <p className={caption}>
                    {edit.profile ? '请选择该好友专用的智能体，绑定前请核对已有记忆和工具权限。' :
                      '新智能体继承启动智能体的模型和速度，通过 Hermes 原生设置共享主智能体的模型账户。会话和记忆独立，初始不启用工具。'}
                  </p>
                  {edit.profile ? (
                    <ProfilePermissions agent={edit.profile} key={edit.profile} onReady={setReady} onSaving={setMcpSaving} />
                  ) : <PolicyHelp />}
                </>
              )}
              <div className="flex flex-wrap justify-end gap-2">
                <Button disabled={applying || mcpSaving} onClick={() => setEdit(undefined)} size="sm" type="button" variant="ghost">取消</Button>
                <Button disabled={cannotSave}
                  loading={applying} onClick={() => void save()} size="sm" type="button"
                  variant={edit.kind === 'revoke' ? 'destructive' : 'default'}>
                  {edit.kind === 'owner' ? '确认设为管理员' : edit.kind === 'revoke' ? '确认撤销' : edit.previous ? '确认改绑' : '确认授权'}
                </Button>
              </div>
            </div>
          )}
          {state.admin && inspecting === undefined && (
            <div className="mt-4 border-t border-border pt-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h5 className="text-xs font-medium text-muted-foreground">已授权好友 · {state.bindings.length}</h5>
                <Button disabled={Boolean(edit || busy)} onClick={() => setInspecting(candidates[0] || '')}
                  size="sm" type="button" variant="outline">工具与 MCP</Button>
              </div>
              <p className={'mt-2 ' + caption}>每位好友的会话和记忆相互独立。请在对应智能体中设置模型、速度和内置工具，在这里放行 MCP 服务。</p>
              {!state.bindings.length && <p className={'mt-2 ' + caption}>尚未授权好友。搜索通讯录即可添加。</p>}
              <div className="max-h-80 divide-y divide-border overflow-auto">
                {state.bindings.map(binding => (
                  <div className={row} key={binding.wxid}>
                    <Identity friend={binding} />
                    <bdi className="break-all text-xs font-medium text-primary">{binding.profile}</bdi>
                    <div className="flex flex-wrap gap-1">
                      <Button disabled={Boolean(edit || busy) || !candidates.includes(binding.profile)} onClick={() => setInspecting(binding.profile)}
                        size="sm" type="button" variant="ghost">权限</Button>
                      <Button disabled={Boolean(edit || busy) || !state.online} onClick={() => begin(binding, 'bind', binding.profile)}
                        size="sm" type="button" variant="secondary">改绑</Button>
                      <Button disabled={Boolean(edit || busy)} onClick={() => begin(binding, 'revoke', binding.profile)}
                        size="sm" type="button" variant="ghost">撤销</Button>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </>
      )}
    </fieldset>
    {state?.admin && state.room_scope && state.rooms && (
      <WechatGroups key={state.room_scope} route={route} stillTargeted={stillTargeted} state={state}
        disabled={Boolean(busy || edit || mcpSaving || inspecting !== undefined)}
        onChanging={setGroupSaving} onRefresh={refresh} />
    )}
    </>
  )
}
