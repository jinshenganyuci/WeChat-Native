import { useQuery } from '@tanstack/react-query'

import { hermesApiAs } from '@/api/client'
import { Tip } from '@/components/ui/tooltip'
import type { SessionInfo } from '@/hermes'
import { $profileRemoteOverrides } from '@/store/profile-remote-override'
import { ambientGatewayOwnsEverySession } from '@/store/session-owner-resolution'

import { PlatformSourceGlyph } from './platform-icon'
import { useWechatScope } from './wechat-scope'
import './wechat-room.css'

// Session list rows keep their gateway peer columns, even in compact mode.
// Some older rows have only the native chat ID. Never infer a group from its title.
type Peer = SessionInfo & { chat_type?: string | null; chat_id?: string | null }

export function isWechatRoom(source: string | null, row: Peer): boolean {
  if (source !== 'wechat_native') return false
  if (row.chat_type) return row.chat_type === 'group'
  return typeof row.chat_id === 'string' && /^[a-zA-Z0-9_-]{1,128}@chatroom$/.test(row.chat_id)
}

// Radix mounts the label only while the tip is open. Share the visible and
// screen-reader lookups without polling the directory for every sidebar row.
function RoomName({ row }: { row: SessionInfo }) {
  const scope = useWechatScope({ connectionId: row.connection_id, profile: row.profile || 'default' })
  // The dashboard endpoint runs on the owner's default profile. A legacy
  // per-profile override could send an untagged session to a different host.
  const overrides = $profileRemoteOverrides.get()
  const exact = Boolean(row.connection_id?.trim()) || (ambientGatewayOwnsEverySession() &&
    overrides[scope.profile || 'default']?.url === overrides.default?.url)
  const room = useQuery({
    enabled: exact,
    queryKey: ['wechat-native-session-room', scope.key, row.id],
    queryFn: async () => {
      const result = await hermesApiAs<{ name: string | null }>({ connectionId: scope.connectionId, profile: 'default' }, {
        method: 'POST', path: '/api/plugins/wechat_native/session-room?profile=default',
        body: { session_id: row.id, agent: scope.backend }
      })
      const name = typeof result?.name === 'string' ? result.name.trim() : ''
      return name && !name.endsWith('@chatroom') ? name : null
    },
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false
  })

  return <bdi>{exact && room.isSuccess && room.data ? room.data : '微信群聊'}</bdi>
}

export function WechatRoomBadge({ row, onOpenChange }: { row: SessionInfo; onOpenChange: (open: boolean) => void }) {
  return (
    <Tip label={<RoomName row={row} />} onOpenChange={onOpenChange} placement="row" side="top">
      <span
        aria-label="微信群聊"
        className="portal-session-source-badge wechat-room-badge"
        data-messaging-source="wechat_native"
        data-slot="session-source-badge"
        role="img"
        tabIndex={0}
      >
        <span aria-hidden="true" className="wechat-room-mark">群</span>
        <PlatformSourceGlyph aria-hidden="true" className="wechat-room-glyph" platformId="wechat_native" platformName="WeChat Native" />
      </span>
    </Tip>
  )
}
