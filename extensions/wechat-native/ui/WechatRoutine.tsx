import { SiWechat } from '@icons-pack/react-simple-icons'
import { useQuery } from '@tanstack/react-query'
import { useRef, useState } from 'react'

import { hermesApiAs } from '@/api/client'
import { useWechatScope as useWechatRoutineScope, wechatScope as wechatRoutineScope } from '@/app/messaging/wechat-scope'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Search } from '@/lib/icons'
import type { CronDeliveryTarget } from '@/types/cron'

import { type Contact, replaceWechat, validContact, WECHAT, wechatRecipient, wechatRoutes, withoutWechat } from './wechat-routes'

type Page = { items: Contact[]; next_cursor?: string; restricted?: boolean }
type Props = {
  available: boolean
  connectionId: null | string
  onChange: (deliver: string) => void
  value: string
}

export { useWechatRoutineScope, wechatRoutineScope }
export type WechatRoutineScope = ReturnType<typeof wechatRoutineScope>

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

type Selection = {
  connectionId: null | string
  label: (id: string) => string
  selected: string[]
  toggle: (id: string, contact?: Contact) => void
  done: () => void
}

// Edit the draft in place. The stable ID selection survives paging and new search terms.
function Picker({ connectionId, done, label, selected, toggle }: Selection) {
  const [q, setQuery] = useState('')
  const [page, setPage] = useState<Page>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const sequence = useRef(0)

  async function search(cursor = '') {
    if (busy) return
    const generation = ++sequence.current
    setBusy(true)
    setError('')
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
      <DialogDescription>可多选好友和群，用于接收每次运行的最终报告。仅需按条件推送时，可留空并在任务中说明分发规则。</DialogDescription>
      <div className="flex flex-wrap gap-2">
        {[WECHAT, WECHAT + ':filehelper'].map(id => (
          <Button aria-pressed={selected.includes(id)} key={id} onClick={() => toggle(id)} type="button"
            variant={selected.includes(id) ? 'default' : 'secondary'}>{wechatRecipient(id)}</Button>
        ))}
      </div>
      {selected.length > 0 && (
        <div className="max-h-28 min-w-0 overflow-auto rounded-lg bg-muted/50 p-2">
          {selected.map(id => (
            <div className="flex min-w-0 items-center gap-2 py-0.5 text-xs" key={id}>
              <bdi className="min-w-0 flex-1 break-all">{label(id)}</bdi>
              <Button aria-label={'移除' + wechatRecipient(id)} onClick={() => toggle(id)} type="button" size="xs" variant="ghost">移除</Button>
            </div>
          ))}
        </div>
      )}
      <div className="flex items-center gap-2">
        <Input aria-label="查找微信好友或群聊" className="min-w-0 flex-1" maxLength={256}
          onChange={event => {
            sequence.current++
            setQuery(event.target.value)
            setBusy(false)
            setError('')
            setPage(undefined)
          }}
          onKeyDown={event => {
            if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
              event.preventDefault()
              void search()
            }
          }}
          placeholder="备注、昵称、群名或微信 ID" value={q}
        />
        <Button loading={busy} onClick={() => void search()} type="button" variant="outline">
          <Search aria-hidden /> {q.trim() ? '查找' : '浏览'}
        </Button>
      </div>
      {error && <p className="text-xs text-destructive" role="alert">{error}</p>}
      {page && (
        <div className="grid min-w-0 gap-2">
          {page.restricted && <p className="text-xs text-muted-foreground">当前配对已关闭好友和群投递。可在「微信主动投递」中恢复。</p>}
          {!page.items.length && <p className="text-xs text-muted-foreground" role="status">本页没有匹配的好友或群聊。</p>}
          <div className="max-h-56 min-w-0 divide-y divide-border overflow-auto">
            {page.items.map(item => {
              const id = WECHAT + ':' + item.target.id
              const selectedHere = selected.includes(id)
              return (
                <button aria-pressed={selectedHere} className="flex w-full items-center justify-between gap-2 rounded-md px-2 py-2 hover:bg-muted focus-visible:outline-ring disabled:opacity-50"
                  disabled={busy || (page.restricted !== false && !selectedHere)} key={id} onClick={() => toggle(id, item)} type="button">
                  <Identity contact={item} />
                  <span className="shrink-0 text-xs text-primary">{selectedHere ? '已选' : '添加'}</span>
                </button>
              )
            })}
          </div>
          {page.next_cursor && (
            <Button disabled={busy} onClick={() => void search(page.next_cursor)} type="button" variant="ghost">下一页</Button>
          )}
        </div>
      )}
      <div className="flex items-center justify-between gap-2">
        <span aria-live="polite" className="text-xs text-muted-foreground">已选 {selected.length} 个收件人</span>
        <Button onClick={done} type="button">完成</Button>
      </div>
    </DialogContent>
  )
}

export default function WechatRoutine({ available, connectionId, onChange, value }: Props) {
  const [open, setOpen] = useState(false)
  const [names, setNames] = useState<Record<string, string>>({})
  const selected = wechatRoutes(value)
  const checked = selected.length > 0
  const blocked = !available && !checked
  const label = (id: string) => (names[id] ? names[id] + ' · ' : '') + wechatRecipient(id)

  function toggle(id: string, contact?: Contact) {
    if (contact) setNames(current => ({ ...current, [id]: display(contact) }))
    const recipients = selected.includes(id) ? selected.filter(route => route !== id) : [...selected, id]
    onChange(replaceWechat(value, recipients))
  }

  return (
    <div className="flex min-w-0 items-start gap-1">
      <label className="routines-check min-w-0 flex-1" data-disabled={blocked || undefined}>
        <Checkbox aria-label="WeChat Native" checked={checked} disabled={blocked}
          onCheckedChange={next => next === true ? setOpen(true) : onChange(withoutWechat(value))} />
        <span className="routines-check-text">
          <span className="inline-flex items-center gap-1.5"><SiWechat aria-hidden color="#07C160" size={16} title="" />WeChat Native</span>
          <span aria-live="polite" className="routines-field-note break-all">
            {checked ? selected.map(id => <bdi className="block" key={id}>{label(id)}</bdi>) : available ? '自动投递最终报告，可多选好友和群' : '请先连接并绑定管理员'}
          </span>
        </span>
      </label>
      {available && (
        <Dialog onOpenChange={setOpen} open={open}>
          <Button aria-label="选择微信收件人" className="mt-1.5" onClick={() => setOpen(true)} size="sm" type="button" variant="ghost">
            {checked ? '编辑' : '选择'}
          </Button>
          {open && <Picker connectionId={connectionId} done={() => setOpen(false)} label={label} selected={selected} toggle={toggle} />}
        </Dialog>
      )}
    </div>
  )
}
