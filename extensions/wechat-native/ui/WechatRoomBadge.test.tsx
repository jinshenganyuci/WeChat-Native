// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { hermesApiAs } from '@/api/client'
import { SimplifiedSessionList } from '@/app/chat/sidebar/simplified-session-list'
import { StableNavigateProvider } from '@/app/stable-navigate'
import { RootTooltipProvider } from '@/components/ui/tooltip'
import type { SessionInfo } from '@/hermes'
import { registerMessagingPlatformSources } from '@/lib/session-source'
import { $profileRemoteOverrides } from '@/store/profile-remote-override'
import { $shellChoice } from '@/store/shell-variant'
import { readSidebarSnapshot, saveSidebarSnapshot } from '@/store/sidebar-snapshot'
import { stubMenuDomApis } from '@/test/jsdom'
import { makeSessionInfo } from '@/test/session-info'

import { isWechatRoom } from './WechatRoomBadge'

vi.mock('@/api/client', async importOriginal => ({
  ...await importOriginal<typeof import('@/api/client')>(),
  hermesApiAs: vi.fn()
}))

const api = vi.mocked(hermesApiAs)
const noop = () => {}
const source = 'wechat_native'
const room = {
  ...makeSessionInfo({ connection_id: 'local', id: 'room1', source, profile: 'default', title: '讨论周末行程' }),
  chat_type: 'group', chat_id: '123@chatroom'
}
const dm = { ...room, id: 'dm1', title: '群聊安排', chat_id: 'alice', chat_type: 'dm' }

function sidebar(sessions: SessionInfo[]) {
  const resume = vi.fn()
  const { container } = render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <StableNavigateProvider>
          <RootTooltipProvider>
            <SimplifiedSessionList activeSessionId={null} ambiguousIds={new Set()} onArchiveSession={noop}
              onBranchSession={noop} onDeleteSession={noop} onResumeSession={resume} onUpdate={noop}
              pinnedIds={new Set()} sessions={sessions} />
          </RootTooltipProvider>
        </StableNavigateProvider>
      </MemoryRouter>
    </QueryClientProvider>
  )
  const badge = (id: string) => container.querySelector<HTMLElement>(
    '[data-session-key*="' + id + '"] [data-slot="session-source-badge"]'
  )!
  return { badge, resume }
}

beforeEach(() => {
  stubMenuDomApis()
  registerMessagingPlatformSources([source])
  $shellChoice.set(true)
  api.mockReset()
})
afterEach(() => {
  cleanup()
  $profileRemoteOverrides.set({})
  vi.unstubAllGlobals()
})

it('preserves the green DM glyph and never looks up a name on list render or DM hover', async () => {
  const { badge } = sidebar([room, dm])
  const group = badge(room.id)
  const direct = badge(dm.id)
  expect(direct.textContent).toBe('')
  expect(group.firstElementChild?.textContent).toBe('群')
  expect(group.lastElementChild?.querySelector('svg')?.style.color).toBe('rgb(7, 193, 96)')
  expect(direct.querySelector('svg')?.style.color).toBe('rgb(7, 193, 96)')
  expect(group.nextElementSibling?.tagName).toBe('TIME')
  fireEvent.pointerMove(direct, { pointerType: 'mouse' })
  await waitFor(() => expect(screen.getByRole('tooltip').textContent).toBe('WeChat Native'))
  expect(api).not.toHaveBeenCalled()
})

it('loads the group name on icon hover without changing row navigation', async () => {
  api.mockResolvedValue({ name: '周末登山队' })
  const { badge, resume } = sidebar([room, dm])
  const group = badge(room.id)
  fireEvent.pointerMove(group.querySelector('svg')!, { pointerType: 'mouse' })
  await waitFor(() => expect(api).toHaveBeenCalled())
  await waitFor(() => expect(document.querySelector('[role="tooltip"]')?.textContent).toBe('周末登山队'))
  expect(api).toHaveBeenCalledTimes(1)
  expect(api).toHaveBeenCalledWith({ connectionId: 'local', profile: 'default' }, {
    method: 'POST', path: '/api/plugins/wechat_native/session-room?profile=default',
    body: { session_id: room.id, agent: 'default' }
  })
  fireEvent.click(group)
  expect(resume).toHaveBeenCalledWith(room.id, room)
})

it('uses the owning profile on keyboard focus and keeps a generic label if no name is available', async () => {
  api.mockResolvedValue({ name: null })
  const { badge } = sidebar([{ ...room, profile: 'alice' }])
  fireEvent.keyDown(document, { key: 'Tab' })
  act(() => badge(room.id).focus())
  await waitFor(() => expect(screen.getByRole('tooltip').textContent).toBe('微信群聊'))
  expect(api.mock.calls[0][1].body).toEqual({ session_id: room.id, agent: 'alice' })
})

it('does not send an untagged session to a different default host', async () => {
  $profileRemoteOverrides.set({ alice: { host: 'other.test', url: 'https://other.test' } })
  const { badge } = sidebar([{ ...room, connection_id: undefined, profile: 'alice' }])
  fireEvent.pointerMove(badge(room.id), { pointerType: 'mouse' })
  await waitFor(() => expect(screen.getByRole('tooltip').textContent).toBe('微信群聊'))
  expect(api).not.toHaveBeenCalled()
})

it('keeps only the native group flag in a sidebar snapshot and respects explicit DM metadata', () => {
  saveSidebarSnapshot('wx-sidebar', [room])
  const cached = readSidebarSnapshot('wx-sidebar')![0]
  expect(isWechatRoom(source, cached)).toBe(true)
  expect(window.localStorage.getItem('wx-sidebar')).not.toContain(room.chat_id)
  expect(isWechatRoom('weixin', room)).toBe(false)
  expect(isWechatRoom(source, { ...room, chat_type: 'dm' })).toBe(false)
  expect(isWechatRoom(source, { ...room, chat_type: undefined })).toBe(true)
})
