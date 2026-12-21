import { SiWechat } from '@icons-pack/react-simple-icons'
import { useStore } from '@nanostores/react'
import { useQuery } from '@tanstack/react-query'
import { useRef, useState } from 'react'

import {
  $apiRequestLocalMode,
  $apiRequestScope,
  ambientOwnerConnectionId,
  getApiRequestConnection,
  hermesApiAs
} from '@/api/client'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Search } from '@/lib/icons'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $fleetRoster, agentBackendProfile } from '@/store/fleet-roster'
import { $profileRemoteOverrides } from '@/store/profile-remote-override'
import type { CronDeliveryTarget } from '@/types/cron'

import { deliveryTargets, toggleDelivery } from './routine-model'
import { type Contact, isWechatRoute, validContact, WECHAT, wechatRecipient, withoutWechat } from './wechat-routes'

type Page = { items: Contact[]; next_cursor?: string; restricted?: boolean }
type Props = {
  available: boolean
  connectionId: null | string
  onChange: (deliver: string) => void
  prompt: string
  value: string
}

type Owner = { connectionId?: null | string; profile?: null | string }

function routingAddress(url?: null | string) {
  if (!url) return null
  try {
    const { origin, pathname } = new URL(url)
    return origin + pathname
  } catch {
    return null
  }
}

/** Capture the same connection and profile as the native routine API. Do not turn an identity-only
 *  local fallback into an explicit request tag, since that would bypass remote profile overrides. */
export function wechatRoutineScope(owner: Owner) {
  const pin = owner.connectionId?.trim()
  const connectionId = pin || getApiRequestConnection()
  const identity = pin || ambientOwnerConnectionId() || null
  const profile = owner.profile?.trim() || null
  const backend = profile && agentBackendProfile({ connectionId: identity, profile })
  const connection = $connectionsRegistry.get()?.connections.find(row => row.id === identity)
  const override = !pin && profile ? $profileRemoteOverrides.get()[profile]?.url : null
  const key = JSON.stringify([
    connectionId, identity, connection?.installId, routingAddress(connection?.url), connection?.host,
    connection?.port, connection?.user, routingAddress(override), profile, backend
  ])
  return { connectionId, key, profile, eligible: profile === 'default' && (backend ?? profile) === 'default' }
}

export type WechatRoutineScope = ReturnType<typeof wechatRoutineScope>

export function useWechatRoutineScope(owner: Owner) {
  useStore($apiRequestScope)
  useStore($apiRequestLocalMode)
  useStore($connectionsRegistry)
  useStore($fleetRoster)
  useStore($profileRemoteOverrides)
  return wechatRoutineScope(owner)
}

/** Only WeChat availability needs its own connection-scoped cache; keep ordinary channels native. */
export function useWechatRoutineTarget({ connectionId, eligible, key }: WechatRoutineScope) {
  return useQuery({
    enabled: eligible,
    queryKey: ['wechat-native-cron-delivery-target', key],
    queryFn: async () => {
      const result = await hermesApiAs<{ targets: CronDeliveryTarget[] }>({ connectionId, profile: 'default' }, {
        path: '/api/cron/delivery-targets?profile=default'
      })
      return Boolean(result.targets?.some(target => target.id === WECHAT && target.home_target_set))
    },
    retry: false
  })
}

function display(contact: Contact) {
  return [...new Set([contact.remark, contact.nickname].filter(name => typeof name === 'string' && name.trim()))].join(' · ')
    || (contact.target.type === 'room' ? '未命名群聊' : '未设置昵称')
}

function Identity({ contact }: { contact: Contact }) {
  return (
    <span className="grid min-w-0 gap-0.5 break-all text-left text-sm">
      <span><span className="mr-2 text-xs text-muted-foreground">{contact.target.type === 'room' ? '群聊' : '好友'}</span><bdi>{display(contact)}</bdi></span>
      <bdi className="select-text font-mono text-xs text-muted-foreground" dir="ltr">{contact.target.id}</bdi>
    </span>
  )
}

/** A separate dialog keeps the draft unchanged while searching. Never apply a first match automatically. */
function Picker({ connectionId, onLock, prompt }: {
  connectionId: null | string
  onLock: (route: string, contact?: Contact) => void
  prompt: string
}) {
  const [q, setQuery] = useState('')
  const [page, setPage] = useState<Page>()
  const [candidate, setCandidate] = useState<Contact>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const sequence = useRef(0)

  async function search(cursor = '') {
    if (busy || !q.trim()) return
    const generation = ++sequence.current
    setBusy(true)
    setError('')
    setCandidate(undefined)
    if (!cursor) setPage(undefined)
    try {
      // Use the same (connection, profile) pair as the current routine, never the focused conversation.
      const result = await hermesApiAs<Page>({ connectionId, profile: 'default' }, {
        method: 'POST', path: '/api/plugins/wechat_native/delivery/targets?profile=default',
        body: { q: q.trim(), ...(cursor ? { cursor } : {}) }
      })
      if (generation !== sequence.current) return
      const items = result.items.filter(validContact)
      if (result.next_cursor && (typeof result.next_cursor !== 'string' || result.next_cursor === cursor)) throw new Error()
      setPage({ ...result, items })
    } catch {
      if (generation === sequence.current) setError('查询失败，请确认分身在线后重试。')
    } finally {
      if (generation === sequence.current) setBusy(false)
    }
  }

  return (
    <DialogContent className="max-w-[min(27rem,92vw)]" bodyClassName="gap-3">
      <DialogTitle>选择微信收件人</DialogTitle>
      <DialogDescription>任务保存后，每次运行的结果都会直接发给指定收件人。</DialogDescription>
      <div className="flex flex-wrap gap-2">
        <Button onClick={() => onLock(WECHAT)} type="button" variant="secondary">管理员私聊</Button>
        <Button onClick={() => onLock(WECHAT + ':filehelper')} type="button" variant="secondary">文件传输助手</Button>
      </div>
      <div className="flex items-center gap-2">
        <Input aria-label="查找微信好友或群聊" className="min-w-0 flex-1" maxLength={128}
          onChange={event => {
            sequence.current++
            setQuery(event.target.value)
            setBusy(false)
            setError('')
            setPage(undefined)
            setCandidate(undefined)
          }}
          onKeyDown={event => {
            if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
              event.preventDefault()
              void search()
            }
          }}
          placeholder="备注、昵称、群名或微信 ID" value={q}
        />
        <Button disabled={!q.trim()} loading={busy} onClick={() => void search()} type="button" variant="outline">
          <Search aria-hidden /> 查找
        </Button>
      </div>
      {error && <p className="text-xs text-destructive" role="alert">{error}</p>}
      {page && !candidate && (
        <div className="grid min-w-0 gap-2">
          <p aria-live="polite" className="text-xs text-muted-foreground">
            {page.items.length ? '请核对 ID 后选择，重名的联系人会分别列出。' : '本页没有匹配的好友或群聊。'}
          </p>
          <div className="max-h-56 min-w-0 divide-y divide-border overflow-auto">
            {page.items.map(item => (
              <button className="block w-full rounded-md px-2 py-2 hover:bg-muted focus-visible:outline-ring"
                disabled={busy} key={item.target.id} onClick={() => setCandidate(item)} type="button">
                <Identity contact={item} />
              </button>
            ))}
          </div>
          {page.next_cursor && (
            <Button disabled={busy} onClick={() => void search(page.next_cursor)} type="button" variant="ghost">下一页</Button>
          )}
        </div>
      )}
      {page && candidate && (
        <div className="grid min-w-0 gap-3 rounded-lg border border-border p-3">
          <Identity contact={candidate} />
          <p className="text-xs leading-5">将投递这项例行任务生成的文字及附件，到点不再询问。</p>
          {prompt.trim() && <p className="max-h-24 overflow-auto whitespace-pre-wrap break-all text-xs text-muted-foreground">{prompt}</p>}
          {page.restricted !== false && <p className="text-xs text-muted-foreground">尚未启用外部收件人，只能选择管理员或文件传输助手。</p>}
          <div className="flex flex-wrap justify-end gap-2">
            <Button onClick={() => setCandidate(undefined)} type="button" variant="ghost">重新选择</Button>
            <Button disabled={page.restricted !== false} type="button"
              onClick={() => page.restricted === false && onLock(WECHAT + ':' + candidate.target.id, candidate)}>
              确认锁定收件人
            </Button>
          </div>
        </div>
      )}
    </DialogContent>
  )
}

export default function WechatRoutine({ available, connectionId, onChange, prompt, value }: Props) {
  const [open, setOpen] = useState(false)
  const [chosen, setChosen] = useState<Contact>()
  const selected = deliveryTargets(value).filter(isWechatRoute)
  const checked = selected.length > 0
  const blocked = !available && !checked
  const label = selected.map(id => wechatRecipient(id)).join('、')
  const name = chosen && selected.length === 1 && selected[0] === WECHAT + ':' + chosen.target.id ? display(chosen) : ''

  function lock(route: string, contact?: Contact) {
    setOpen(false)
    setChosen(contact)
    onChange(toggleDelivery(withoutWechat(value), route, true))
  }

  return (
    <div className="flex min-w-0 items-start gap-1">
      <label className="routines-check min-w-0 flex-1" data-disabled={blocked || undefined}>
        <Checkbox aria-label="WeChat Native" checked={checked} disabled={blocked}
          onCheckedChange={next => next === true ? lock(WECHAT) : onChange(withoutWechat(value))} />
        <span className="routines-check-text">
          <span className="inline-flex items-center gap-1.5"><SiWechat aria-hidden color="#07C160" size={16} title="" />WeChat Native</span>
          <span aria-live="polite" className="routines-field-note break-all">
            {checked ? <>{name && <bdi>{name} · </bdi>}<bdi dir="ltr">{label}</bdi></> : available ? '默认发给管理员' : '请先连接并绑定管理员'}
          </span>
        </span>
      </label>
      {checked && available && (
        <Dialog onOpenChange={setOpen} open={open}>
          <Button aria-label="更换微信收件人" className="mt-1.5" onClick={() => setOpen(true)} size="sm" type="button" variant="ghost">更换</Button>
          {open && <Picker connectionId={connectionId} onLock={lock} prompt={prompt} />}
        </Dialog>
      )}
    </div>
  )
}
