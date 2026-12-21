// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import WechatRoutine from './WechatRoutine'

const api = vi.fn()
vi.mock('@/api/client', () => ({ hermesApiAs: (...args: unknown[]) => api(...args) }))
vi.mock('@/app/messaging/wechat-scope', () => ({ useWechatScope: vi.fn(), wechatScope: vi.fn() }))
vi.mock('@/i18n', () => ({ useI18n: () => ({ t: { common: { close: '关闭' } } }) }))

const room = { target: { type: 'room', id: '42@chatroom' }, nickname: '星河' }
const friend = { target: { type: 'contact', id: 'wxid_ling' }, nickname: '星河', is_friend: true }
const another = { target: { type: 'room', id: '84@chatroom' }, nickname: '星河二群' }

function Harness({ initial = 'telegram', available = true, connectionId = 'test-a' }) {
  const [value, setValue] = useState(initial)
  return (
    <>
      <WechatRoutine key={connectionId} available={available} connectionId={connectionId} onChange={setValue} value={value} />
      <output data-testid="routes">{value}</output>
    </>
  )
}

const routes = () => screen.getByTestId('routes').textContent
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
function search(q: string) {
  fireEvent.change(screen.getByLabelText('查找微信好友或群聊'), { target: { value: q } })
  click('查找')
}

beforeEach(() => { api.mockReset() })
afterEach(cleanup)

describe('WeChat Native routine delivery', () => {
  it('keeps multiple friends and groups across pages and lets the owner remove individual destinations', async () => {
    api.mockResolvedValueOnce({ items: [room, friend], restricted: false, next_cursor: 'next' })
      .mockResolvedValueOnce({ items: [another], restricted: false })
    render(<Harness />)
    click('选择微信收件人')
    expect(routes()).toBe('telegram')
    search('星河')
    fireEvent.click((await screen.findByText('42@chatroom')).closest('button')!)
    fireEvent.click(screen.getByText('wxid_ling').closest('button')!)
    click('下一页')
    fireEvent.click((await screen.findByText('84@chatroom')).closest('button')!)
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-a', profile: 'default' }, {
      method: 'POST', path: '/api/plugins/wechat_native/delivery/targets?profile=default', body: { q: '星河', cursor: 'next' }
    })
    expect(screen.getByText('已选 3 个收件人')).toBeTruthy()
    click('完成')
    expect(routes()).toBe('telegram,wechat_native:42@chatroom,wechat_native:wxid_ling,wechat_native:84@chatroom')
    click('选择微信收件人')
    click('移除群聊 · 42@chatroom')
    click('文件传输助手')
    click('管理员私聊')
    click('完成')
    expect(routes()).toBe('telegram,wechat_native:wxid_ling,wechat_native:84@chatroom,wechat_native:filehelper,wechat_native')
    fireEvent.click(screen.getByRole('checkbox', { name: 'WeChat Native' }))
    expect(routes()).toBe('telegram')
  })

  it('does not add a default destination for a conditional tool-only task', () => {
    render(<Harness initial="local" />)
    fireEvent.click(screen.getByRole('checkbox', { name: 'WeChat Native' }))
    expect(screen.getByText(/按条件推送/)).toBeTruthy()
    click('完成')
    expect(routes()).toBe('local')
    expect(api).not.toHaveBeenCalled()
  })

  it('does not carry results across searches or connections', async () => {
    let complete: (value: unknown) => void = () => {}
    api.mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
      .mockResolvedValueOnce({ items: [friend], restricted: false })
    const view = render(<Harness />)
    click('选择微信收件人')
    search('星河')
    search('wxid_ling')
    await screen.findByText('wxid_ling')
    await act(async () => complete({ items: [room], restricted: false }))
    expect(screen.queryByText('42@chatroom')).toBeNull()
    view.rerender(<Harness connectionId="other" available={false} />)
    expect(screen.queryByText('wxid_ling')).toBeNull()
    expect(screen.queryByRole('button', { name: '选择微信收件人' })).toBeNull()
    expect(routes()).toBe('telegram')
  })

  it('honors an explicit revocation but permits removal of existing recipients', async () => {
    api.mockResolvedValueOnce({ items: [room, friend], restricted: true })
    render(<Harness initial="wechat_native:42@chatroom" />)
    click('选择微信收件人')
    click('浏览')
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({ body: { q: '' } }))
    const button = (await screen.findByText('wxid_ling')).closest('button')!
    expect(button.disabled).toBe(true)
    click('移除群聊 · 42@chatroom')
    expect(routes()).toBe('local')
  })
})
