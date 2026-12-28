// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { WritableAtom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $apiRequestScope } from '@/api/client'
import { $focusedAgentOwner } from '@/store/focused-agent'
import { $settingsScopeProfile } from '@/store/settings-scope'

import WechatNative, { useWechatNativeSetup, needsWechatNativeSetup } from './WechatNative'

const api = vi.fn()
const updates = vi.fn()
const rest = vi.fn()
const restart = vi.fn()
const watch = vi.fn()
const refreshProfiles = vi.fn()
const refreshFleetRoster = vi.fn()
vi.mock('@/store/profile', () => ({ refreshProfiles }))
vi.mock('@/store/fleet-roster', () => ({ refreshFleetRoster }))

vi.mock('@/api/client', async () => {
  const { atom } = await import('nanostores')
  return {
    $apiRequestScope: atom({ connectionId: 'test-a', profile: 'default' }),
    hermesApiAs: (owner: unknown, request: { path: string }) => request.path.startsWith(updatePrefix)
      ? updates(owner, request) : api(owner, request)
  }
})
vi.mock('@/api/plugins', () => ({ pluginRest: (...args: unknown[]) => rest(...args) }))
vi.mock('@/store/connection-registry-state', async () => {
  const { atom } = await import('nanostores')
  return { $connectionsRegistry: atom(null) }
})
vi.mock('@/store/focused-agent', async () => {
  const { atom } = await import('nanostores')
  return { $focusedAgentOwner: atom({ connectionId: 'test-a', profile: 'default' }) }
})
vi.mock('@/store/settings-scope', async () => {
  const { atom } = await import('nanostores')
  return { $settingsScopeProfile: atom('default') }
})
vi.mock('@/store/system-actions', async () => {
  const { atom } = await import('nanostores')
  return {
    $gatewayRestarting: atom(false),
    runGatewayRestart: (...args: unknown[]) => restart(...args),
    watchGatewayRestartOutcome: (...args: unknown[]) => watch(...args)
  }
})
vi.mock('../settings/profile-scope', () => ({ useSettingsOwner: () => undefined }))

const needsPairing = { paired: false, endpoint: '', account_id: '', managed: false, enabled: false, restart_required: false }
const exampleAddress = '192.0.2.34'
const exampleToken = 'fake-once-token'
const paired = { ...needsPairing, paired: true, endpoint: exampleAddress, account_id: 'dummy_account', managed: true, enabled: true }
const statusPath = '/api/plugins/wechat_native/pairing'
const updatePrefix = '/api/plugins/wechat_native/updates/'
const installed = { current: '0.13.0', builtin: '0.13.0', running: '0.13.0', state: 'current' }
const available = { ...installed, available: '0.13.1', revision: 'd'.repeat(40), state: 'available' }
const pending = { ...installed, current: '0.13.1', previous: '0.13.0', restart_started: true, state: 'pending' }
const staged = { ...installed, current: '0.13.1', previous: '0.13.0', state: 'staged', message: '版本已暂存，消息网关下次启用时生效。' }
const upgraded = { ...installed, current: '0.13.1', previous: '0.13.0', running: '0.13.1' }

function setOwner(connectionId: string, profile = 'default') {
  const settings = $settingsScopeProfile as WritableAtom<string>
  const focus = $focusedAgentOwner as WritableAtom<{ connectionId: string; profile: string } | null>
  act(() => {
    settings.set(profile)
    focus.set({ connectionId, profile })
    $apiRequestScope.set({ connectionId, profile })
  })
}

async function enterForm() {
  const token = (await screen.findByLabelText('一次性配对 Token')) as HTMLInputElement
  const address = screen.getByLabelText('手机地址')
  expect(token.type).toBe('password')
  fireEvent.change(address, { target: { value: '  ' + exampleAddress + '  ' } })
  fireEvent.change(token, { target: { value: exampleToken } })
  return token
}

beforeEach(() => {
  vi.resetAllMocks()
  setOwner('test-a')
  api.mockResolvedValue(needsPairing)
  updates.mockResolvedValue(installed)
  rest.mockResolvedValue({
    owner_dm_only: true, online: true, admin: '', profile: 'default', profiles: ['default'], bindings: []
  })
  restart.mockResolvedValue(true)
  watch.mockResolvedValue(true)
})
afterEach(cleanup)

function Setup({ registered = false }: { registered?: boolean }) {
  return useWechatNativeSetup(registered ? [{ id: 'wechat_native' }] : [], 'default')
}

describe('WeChat Native App pairing', () => {
  it('presents first setup for the default profile before the adapter is registered', async () => {
    expect(needsWechatNativeSetup([], 'default')).toBe(true)
    expect(needsWechatNativeSetup([], { profile: 'worker' })).toBe(false)
    expect(needsWechatNativeSetup([{ id: 'wechat_native' }], 'default')).toBe(false)
    render(<Setup />)
    const article = screen.getByText('WeChat Native').closest('details')!
    article.open = true
    fireEvent(article, new Event('toggle'))
    await enterForm()
    expect(screen.queryByText(/docker compose/)).toBeNull()
  })

  it('keeps the owner picker open when the gateway publishes its platform during pairing', async () => {
    let complete: (value: typeof paired) => void = () => {}
    api.mockResolvedValueOnce(needsPairing).mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
    const view = render(<Setup />)
    const article = screen.getByText('WeChat Native').closest('details')!
    article.open = true
    fireEvent(article, new Event('toggle'))
    const token = await enterForm()
    fireEvent.submit(token.form!)
    view.rerender(<Setup registered />)
    await act(async () => complete(paired))
    await screen.findByRole('heading', { name: '选择管理员' })
    expect(api).toHaveBeenCalledTimes(2)
    article.open = false
    fireEvent(article, new Event('toggle'))
    expect(screen.queryByText('WeChat Native')).toBeNull()
  })

  it('posts once with a connection pin, clears Token immediately and progresses to choosing the administrator', async () => {
    let complete: (value: typeof paired) => void = () => {}
    api.mockResolvedValueOnce(needsPairing).mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
    render(<WechatNative />)
    const token = await enterForm()
    fireEvent.submit(token.form!)
    fireEvent.submit(token.form!)
    expect(token.value).toBe('')
    expect(api.mock.calls).toHaveLength(2)
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({
      body: { address: exampleAddress, token: exampleToken }, method: 'POST', path: statusPath + '/connect?profile=default'
    }))
    await act(async () => complete(paired))
    await screen.findByRole('heading', { name: '选择管理员' })
    expect(restart).not.toHaveBeenCalled()
  })

  it('offers the native restart only on explicit confirmation and refreshes afterward', async () => {
    api.mockResolvedValueOnce(needsPairing).mockResolvedValueOnce({ ...paired, restart_required: true }).mockResolvedValueOnce(paired)
    render(<WechatNative />)
    const token = await enterForm()
    fireEvent.submit(token.form!)
    const button = await screen.findByRole('button', { name: '重启消息网关' })
    expect(restart).not.toHaveBeenCalled()
    fireEvent.click(button)
    await screen.findByRole('heading', { name: '选择管理员' })
    expect(restart).toHaveBeenCalledWith({ connectionId: 'test-a', profile: 'default' }, { confirm: true })
  })

  it('observes a backend-started restart without starting it twice', async () => {
    api.mockResolvedValueOnce(needsPairing)
      .mockResolvedValueOnce({ ...paired, restart_started: true, restart_required: true })
      .mockResolvedValueOnce(paired)
    render(<WechatNative />)
    const token = await enterForm()
    fireEvent.submit(token.form!)
    await screen.findByRole('heading', { name: '选择管理员' })
    expect(watch).toHaveBeenCalledWith({ connectionId: 'test-a', profile: 'default' })
    expect(restart).not.toHaveBeenCalled()
  })

  it('requires confirmation for disconnect and leaves a manual pairing alone', async () => {
    api.mockResolvedValueOnce({ ...paired, managed: false })
      .mockResolvedValueOnce(paired).mockResolvedValueOnce(needsPairing)
    render(<WechatNative />)
    await screen.findByText('当前为手动配对。该连接仍可继续使用。')
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull()
    expect(screen.queryByRole('switch', { name: '启用消息平台' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '刷新配对状态' }))
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }))
    expect(api).toHaveBeenCalledTimes(2)
    fireEvent.click(screen.getByRole('button', { name: '确认解绑' }))
    await screen.findByLabelText('一次性配对 Token')
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({
      body: {}, method: 'POST', path: statusPath + '/disconnect?profile=default'
    }))
  })

  it('drops the Token when switching connection and never submits for a non-default agent', async () => {
    render(<WechatNative />)
    await enterForm()
    setOwner('test-b')
    const token = (await screen.findByLabelText('一次性配对 Token')) as HTMLInputElement
    expect(token.value).toBe('')
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-b', profile: 'default' }, expect.objectContaining({ method: 'GET' }))
    setOwner('test-b', 'friend')
    expect(screen.queryByLabelText('一次性配对 Token')).toBeNull()
    expect(api.mock.calls).toHaveLength(2)
  })

  it('pauses delivery without unpairing and can enable from the same screen', async () => {
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce({ ...paired, enabled: false }).mockResolvedValueOnce(paired)
    render(<WechatNative />)
    const button = await screen.findByRole('switch', { name: '启用消息平台' })
    expect(button.getAttribute('aria-checked')).toBe('true')
    fireEvent.click(button)
    await screen.findByText('微信消息平台已暂停，绑定和管理员设置已保留。')
    expect(button.getAttribute('aria-checked')).toBe('false')
    expect(screen.getByRole('button', { name: '重新配对' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '解除绑定' })).toBeTruthy()
    expect(screen.getByText('dummy_account')).toBeTruthy()
    fireEvent.click(button)
    await screen.findByText('微信消息平台已启用。')
    expect(button.getAttribute('aria-checked')).toBe('true')
    expect(api.mock.calls.filter(([, req]) => req.method === 'POST').map(([, req]) => [req.path, req.body])).toEqual([
      [statusPath + '/switch?profile=default', { enabled: false }],
      [statusPath + '/switch?profile=default', { enabled: true }]
    ])
  })

  it('warns about replacement and drops unsent credentials when cancelled', async () => {
    api.mockResolvedValueOnce({ ...paired, enabled: false })
    render(<WechatNative />)
    fireEvent.click(await screen.findByRole('button', { name: '重新配对' }))
    const token = await enterForm()
    expect(screen.getByText(/新连接会替换此 Hermes 的现有绑定/)).toBeTruthy()
    expect(token.value).toBe(exampleToken)
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(screen.queryByLabelText('一次性配对 Token')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '重新配对' }))
    expect((screen.getByLabelText('一次性配对 Token') as HTMLInputElement).value).toBe('')
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('shows what to do when another Hermes is consuming events', async () => {
    const paused = { ...paired, enabled: false }
    api.mockResolvedValueOnce(paused)
      .mockRejectedValueOnce(Object.assign(new Error(), { body: JSON.stringify({ detail: 'other_active' }) }))
      .mockResolvedValueOnce(paused)
    render(<WechatNative />)
    fireEvent.click(await screen.findByRole('switch', { name: '启用消息平台' }))
    await screen.findByText('另一台 Hermes 正在接收消息，请先在那里关闭消息平台。')
    expect(screen.getByRole('switch', { name: '启用消息平台' }).getAttribute('aria-checked')).toBe('false')
  })

  it('reports a storage failure on initial load without exposing the response body', async () => {
    api.mockRejectedValueOnce(Object.assign(new Error(exampleToken), {
      body: JSON.stringify({ detail: 'unsafe_storage', message: exampleToken })
    }))
    render(<WechatNative setup />)
    expect((await screen.findByRole('alert')).textContent).toBe('无法安全保存或读取配对凭据。请检查 Hermes 数据目录的属主和权限。')
    expect(screen.queryByText(/请确认 Hermes 已安装/)).toBeNull()
    expect(api.mock.calls.map(([, req]) => req.method)).toEqual(['GET'])
  })

  it.each([
    ['unsafe_storage', '无法安全保存或读取配对凭据。请检查 Hermes 数据目录的属主和权限。'],
    ['busy', '已有配对操作正在处理。请稍等片刻，再刷新配对状态。'],
    ['dependency_missing', '当前 Hermes 镜像缺少配对组件。请升级 Docker-Hermes。'],
    ['invalid_response', '无法验证手机返回的配对信息。请先刷新并核对两端的绑定状态。'],
    ['pairing_unavailable', 'Hermes 暂时无法完成配对。请先刷新配对状态。若仍异常，请检查 Hermes 服务。'],
    ['invalid_request', 'Hermes 无法处理这次配对请求。请刷新页面并核对 WebUI 和服务的版本。']
  ])('shows only the local message for %s and refreshes without repeating the POST', async (detail, message) => {
    const privateDetail = 'fixture-private-server-value'
    api.mockResolvedValueOnce(needsPairing).mockRejectedValueOnce(Object.assign(new Error(exampleToken), {
      body: JSON.stringify({ detail, message: privateDetail, token: exampleToken })
    }))
    const { container } = render(<WechatNative />)
    const token = await enterForm()
    fireEvent.submit(token.form!)
    expect((await screen.findByRole('alert')).textContent).toBe(message)
    expect(container.textContent).not.toContain(privateDetail)
    expect(container.textContent).not.toContain(exampleToken)
    await waitFor(() => expect(api.mock.calls.map(([, req]) => req.method)).toEqual(['GET', 'POST', 'GET']))
    expect(token.value).toBe('')
  })

  it('does not display a secret echoed in an error or resubmit after a lost response', async () => {
    api.mockResolvedValueOnce(needsPairing).mockRejectedValueOnce(Object.assign(new Error(exampleToken), { body: JSON.stringify({ detail: exampleToken }) }))
    const { container } = render(<WechatNative />)
    const token = await enterForm()
    fireEvent.submit(token.form!)
    await screen.findByRole('alert')
    expect(screen.getByRole('alert').textContent).toBe('暂时无法确认结果。请核对手机状态和局域网连接。')
    expect(container.textContent).not.toContain(exampleToken)
    await waitFor(() => expect(api.mock.calls).toHaveLength(3))
    expect(api.mock.calls.filter(([, req]) => req.method === 'POST')).toHaveLength(1)
    expect(token.value).toBe('')
  })
})

describe('WeChat Native version management', () => {
  async function check() {
    fireEvent.click(await screen.findByRole('button', { name: '检查更新' }))
  }

  it('only reads local status on open and installs the exact checked revision once', async () => {
    updates.mockResolvedValueOnce(installed).mockResolvedValueOnce(available).mockResolvedValueOnce(pending)
      .mockResolvedValueOnce(upgraded)
    render(<WechatNative />)
    await screen.findByText('运行中 v0.13.0')
    expect(updates.mock.calls).toHaveLength(1)
    await check()
    const button = await screen.findByRole('button', { name: '升级微信插件' })
    fireEvent.click(button)
    fireEvent.click(button)
    await screen.findByText('插件 v0.13.1 已生效。')
    expect(screen.getByText('运行中 v0.13.1')).toBeTruthy()
    expect(screen.getByText('镜像内置 v0.13.0')).toBeTruthy()
    expect(screen.getByRole('button', { name: '回滚到 v0.13.0' })).toBeTruthy()
    expect(updates.mock.calls.map(([owner, req]) => [owner.connectionId, owner.profile, req.method,
      req.path.slice(updatePrefix.length), req.body])).toEqual([
      ['test-a', 'default', 'GET', 'status?profile=default', undefined],
      ['test-a', 'default', 'POST', 'check?profile=default', {}],
      ['test-a', 'default', 'POST', 'install?profile=default', { expected: '0.13.0', revision: available.revision }],
      ['test-a', 'default', 'GET', 'status?profile=default', undefined]
    ])
    expect(watch).toHaveBeenCalledWith({ connectionId: 'test-a', profile: 'default' })
    expect(restart).not.toHaveBeenCalled()
  })

  it('keeps rollback accessible before pairing and uses the native restart only when needed', async () => {
    updates.mockResolvedValueOnce(upgraded).mockResolvedValueOnce({
      ...installed, state: 'pending', running: upgraded.current, restart_started: false
    }).mockResolvedValueOnce({ ...installed, state: 'rolled_back' })
    render(<WechatNative />)
    await screen.findByLabelText('一次性配对 Token')
    fireEvent.click(await screen.findByRole('button', { name: '回滚到 v0.13.0' }))
    await screen.findByText('已回滚，当前运行 v0.13.0。')
    expect(updates).toHaveBeenNthCalledWith(2, { connectionId: 'test-a', profile: 'default' }, expect.objectContaining({
      path: updatePrefix + 'rollback?profile=default', method: 'POST', body: { expected: '0.13.1' }
    }))
    expect(restart).toHaveBeenCalledWith({ connectionId: 'test-a', profile: 'default' })
    expect(watch).not.toHaveBeenCalled()
  })

  it('keeps a stopped gateway staged version reversible without restarting it', async () => {
    updates.mockResolvedValueOnce(staged).mockResolvedValueOnce({ ...installed, state: 'rolled_back' })
    render(<WechatNative />)
    await screen.findByText('版本已暂存，消息网关下次启用时生效。')
    expect(screen.getByRole('button', { name: '检查更新' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '回滚到 v0.13.0' }))
    await screen.findByText('已回滚，当前运行 v0.13.0。')
    expect(restart).not.toHaveBeenCalled()
    expect(updates.mock.calls.map(([, req]) => req.method)).toEqual(['GET', 'POST', 'GET'])
  })

  it('does not offer an incompatible update or install a malformed release', async () => {
    updates.mockResolvedValueOnce(installed).mockResolvedValueOnce({
      ...available, state: 'image_required', message: '此版本更新了 WebUI 和定时适配。'
    }).mockResolvedValueOnce({ ...available, revision: 'main' })
    render(<WechatNative />)
    await check()
    await screen.findByText('本次需要更新 Docker 镜像。')
    expect(screen.getByText(/更新了 WebUI/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: '升级微信插件' })).toBeNull()
    await check()
    await screen.findByText('暂时无法确认插件状态。请稍后刷新。')
    expect(screen.queryByRole('button', { name: '升级微信插件' })).toBeNull()
    expect(updates.mock.calls).toHaveLength(3)
    expect(restart).not.toHaveBeenCalled()
  })

  it('never treats an accepted restart as success when the loader reports an automatic recovery', async () => {
    updates.mockResolvedValueOnce(installed).mockResolvedValueOnce(available).mockResolvedValueOnce(pending)
      .mockResolvedValueOnce({ ...installed, state: 'rolled_back' })
    render(<WechatNative />)
    await check()
    fireEvent.click(await screen.findByRole('button', { name: '升级微信插件' }))
    await screen.findByText('新版未能启动，插件已自动回退。')
    expect(screen.getByText('运行中 v0.13.0')).toBeTruthy()
    expect(screen.queryByText(/已生效/)).toBeNull()
  })

  it('keeps checking until the runtime reports the expected version and never repeats the write', async () => {
    vi.useFakeTimers()
    try {
      updates.mockResolvedValueOnce(installed).mockResolvedValueOnce(available).mockResolvedValueOnce(pending)
        .mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(pending).mockResolvedValueOnce(upgraded)
      render(<WechatNative />)
      await act(async () => {})
      fireEvent.click(screen.getByRole('button', { name: '检查更新' }))
      await act(async () => {})
      fireEvent.click(screen.getByRole('button', { name: '升级微信插件' }))
      await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
      expect(screen.queryByText(/已生效/)).toBeNull()
      await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
      expect(screen.getByText('插件 v0.13.1 已生效。')).toBeTruthy()
      expect(updates.mock.calls.filter(([, req]) => req.method === 'POST')).toHaveLength(2)
      expect(watch).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('reads back status after a lost installation response without exposing transport data', async () => {
    updates.mockResolvedValueOnce(installed).mockResolvedValueOnce(available)
      .mockRejectedValueOnce(Object.assign(new Error(exampleToken), {
        body: JSON.stringify({ detail: '插件包校验失败。', token: exampleToken })
      })).mockResolvedValueOnce(installed)
    const { container } = render(<WechatNative />)
    await check()
    fireEvent.click(await screen.findByRole('button', { name: '升级微信插件' }))
    await screen.findByText('插件包校验失败。')
    expect(container.textContent).not.toContain(exampleToken)
    expect(updates.mock.calls.map(([, req]) => req.method)).toEqual(['GET', 'POST', 'POST', 'GET'])
    expect(screen.queryByRole('button', { name: '升级微信插件' })).toBeNull()
    expect(restart).not.toHaveBeenCalled()
  })

  it('drops stale install responses when switching connections or profiles', async () => {
    let finish: (value: typeof pending) => void = () => {}
    updates.mockResolvedValueOnce(installed).mockResolvedValueOnce(available)
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    render(<WechatNative />)
    await check()
    fireEvent.click(await screen.findByRole('button', { name: '升级微信插件' }))
    setOwner('test-b')
    await act(async () => finish(pending))
    await screen.findByText('运行中 v0.13.0')
    expect(watch).not.toHaveBeenCalled()
    expect(restart).not.toHaveBeenCalled()
    expect(updates).toHaveBeenLastCalledWith({ connectionId: 'test-b', profile: 'default' }, expect.objectContaining({
      path: updatePrefix + 'status?profile=default', method: 'GET'
    }))
    setOwner('test-b', 'friend')
    expect(screen.queryByRole('region', { name: '微信插件' })).toBeNull()
    expect(updates.mock.calls).toHaveLength(4)
  })

  it('offers manual recovery for an interrupted activation and does not repeat an install', async () => {
    updates.mockResolvedValueOnce(pending).mockResolvedValueOnce(upgraded)
    render(<WechatNative />)
    fireEvent.click(await screen.findByRole('button', { name: '重新应用插件' }))
    await screen.findByText('插件 v0.13.1 已生效。')
    expect(restart).toHaveBeenCalledTimes(1)
    expect(watch).not.toHaveBeenCalled()
    expect(updates.mock.calls.map(([, req]) => req.method)).toEqual(['GET', 'GET'])
  })
})

const deliveryPolicyPath = '/api/plugins/wechat_native/delivery/policy?profile=default'
const editableDelivery = { enabled: false, editable: true, binding_token: 'a'.repeat(64) }

function openDelivery() {
  const panel = screen.getByText('微信主动投递').closest('details')!
  panel.open = true
  fireEvent(panel, new Event('toggle'))
}

describe('WeChat Native external delivery setting', () => {
  it('separates owner group access from the friend opt-in switch', async () => {
    api.mockResolvedValueOnce(paired)
    rest.mockResolvedValueOnce({
      owner_dm_only: false, friends_enabled: false, online: true,
      admin: 'demo', profile: 'default', profiles: ['default'], bindings: []
    })
    render(<WechatNative />)
    await screen.findByText('当前仅管理员可私聊或在群里 @ 机器人。')
    expect(screen.queryByText('当前仅回复管理员私聊。')).toBeNull()
  })
  it('toggles direct delivery for the current binding without an extra confirmation', async () => {
    const enabled = { ...editableDelivery, enabled: true, binding_token: 'b'.repeat(64) }
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(editableDelivery)
      .mockResolvedValueOnce(enabled).mockResolvedValueOnce(editableDelivery)
    render(<WechatNative />)
    await screen.findByText('微信主动投递')
    expect(api.mock.calls).toHaveLength(1)
    openDelivery()
    const toggle = await screen.findByRole('switch', { name: '允许主动投递到好友和群' }) as HTMLButtonElement
    await waitFor(() => expect(toggle.disabled).toBe(false))
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    expect(screen.getByText(/你本人在 Hermes 桌面端或网页版.*默认智能体.*直接发送消息或文件/)).toBeTruthy()
    expect(screen.getByText(/一次性或周期定时任务.*自动投递结果.*满足条件时调用微信工具或 MCP 发送.*无需逐次确认/)).toBeTruthy()
    expect(screen.getByText(/管理员可以私聊机器人.*群里 @ 机器人.*其他群成员、好友和独立智能体无权代发/)).toBeTruthy()
    expect(screen.getByText(/手机 App 的「Hermes 配对」.*当前绑定.*主动外发授权/)).toBeTruthy()
    fireEvent.click(toggle)
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
    expect(screen.queryByRole('button', { name: '确认开启好友和群投递' })).toBeNull()
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({
      path: deliveryPolicyPath, method: 'POST', body: { binding_token: 'a'.repeat(64), enabled: true }
    }))
    fireEvent.click(toggle)
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'))
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({
      path: deliveryPolicyPath, method: 'POST', body: { binding_token: 'b'.repeat(64), enabled: false }
    }))
  })

  it('keeps a previously authorized binding enabled without another prompt or write', async () => {
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce({ ...editableDelivery, enabled: true })
    render(<WechatNative />)
    await screen.findByText('微信主动投递')
    openDelivery()
    const toggle = await screen.findByRole('switch', { name: '允许主动投递到好友和群' })
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
    expect(screen.queryByRole('button', { name: '确认开启好友和群投递' })).toBeNull()
    expect(api.mock.calls.map(([, req]) => req.method)).toEqual(['GET', 'GET'])
  })

  it('makes the service setting read-only after a connection change', async () => {
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(editableDelivery)
      .mockResolvedValueOnce(paired).mockResolvedValueOnce({ enabled: false, editable: false, binding_token: '' })
    render(<WechatNative />)
    await screen.findByText('微信主动投递')
    openDelivery()
    const toggle = await screen.findByRole('switch', { name: '允许主动投递到好友和群' }) as HTMLButtonElement
    await waitFor(() => expect(toggle.disabled).toBe(false))
    setOwner('test-b')
    await screen.findByText('微信主动投递')
    expect(screen.queryByRole('button', { name: '确认开启好友和群投递' })).toBeNull()
    openDelivery()
    await screen.findByText('此设置由服务环境固定。')
    expect((screen.getByRole('switch', { name: '允许主动投递到好友和群' }) as HTMLButtonElement).disabled).toBe(true)
    expect(api.mock.calls.filter(([, req]) => req.method === 'POST')).toHaveLength(0)
  })
})

const progressPath = '/api/plugins/wechat_native/progress?profile=default'
const progressSettings = {
  dm_mode: 'smart', group_mode: 'simple', delay_seconds: 10, interval_seconds: 30,
  show_stage: true, quote_groups: true, typing: true
}
const progress = {
  settings: progressSettings, typing_available: false,
  active: [{ chat_type: 'group', stage: '正在查询资料', elapsed_seconds: 11, chat_id: 'fixture-private-chat' }]
}

function toggleProgress(open: boolean) {
  const panel = screen.getByText('工作状态提示').closest('details')!
  panel.open = open
  fireEvent(panel, new Event('toggle'))
}

describe('WeChat Native work status', () => {
  it('loads only on expansion and saves one set of settings to the active connection', async () => {
    const settings = { ...progressSettings, dm_mode: 'off', group_mode: 'detailed', delay_seconds: 12, quote_groups: false }
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(progress).mockResolvedValueOnce({ ...progress, settings })
    const { container } = render(<WechatNative />)
    await screen.findByText('工作状态提示')
    expect(api.mock.calls).toHaveLength(1)
    toggleProgress(true)
    expect((await screen.findByRole('combobox', { name: '私聊文字提示' }) as HTMLSelectElement).value).toBe('smart')
    expect((screen.getByRole('combobox', { name: '群聊文字提示' }) as HTMLSelectElement).value).toBe('simple')
    expect(screen.getByText(/当前手机暂未提供原生输入提示/)).toBeTruthy()
    const tasks = within(screen.getByRole('region', { name: '当前微信任务' }))
    expect(tasks.getByText('群聊')).toBeTruthy()
    expect(tasks.getByText('正在查询资料')).toBeTruthy()
    expect(tasks.getByText('11 秒')).toBeTruthy()
    expect(container.textContent).not.toContain('fixture-private-chat')

    fireEvent.change(screen.getByRole('combobox', { name: '私聊文字提示' }), { target: { value: 'off' } })
    fireEvent.change(screen.getByRole('combobox', { name: '群聊文字提示' }), { target: { value: 'detailed' } })
    const delay = screen.getByRole('spinbutton', { name: '首次提示延迟（秒）' })
    fireEvent.change(delay, { target: { value: '2' } })
    const save = screen.getByRole('button', { name: '保存设置' }) as HTMLButtonElement
    expect(save.disabled).toBe(true)
    fireEvent.change(delay, { target: { value: '12' } })
    fireEvent.click(screen.getByRole('switch', { name: '群聊引用原消息' }))
    fireEvent.click(save)
    await screen.findByText('设置已保存。')
    expect(api.mock.calls.filter(([, req]) => req.path === progressPath)).toEqual([
      [{ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({ method: 'GET' })],
      [{ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({ method: 'POST', body: settings })]
    ])
  })

  it('updates the tasks without replacing edits and stops polling when collapsed', async () => {
    vi.useFakeTimers()
    try {
      const next = { ...progress, settings: { ...progressSettings, group_mode: 'off' },
        active: [{ chat_type: 'dm', stage: '正在发回微信', elapsed_seconds: 17 }] }
      api.mockResolvedValueOnce(paired).mockResolvedValueOnce(progress).mockResolvedValue(next)
      render(<WechatNative />)
      await act(async () => {})
      toggleProgress(true)
      await act(async () => {})
      const group = screen.getByRole('combobox', { name: '群聊文字提示' }) as HTMLSelectElement
      fireEvent.change(group, { target: { value: 'smart' } })

      await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
      expect(screen.getByText('正在发回微信')).toBeTruthy()
      expect(group.value).toBe('smart')
      fireEvent.click(screen.getByRole('button', { name: '还原' }))
      expect(group.value).toBe('off')
      toggleProgress(false)
      await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
      expect(api.mock.calls.filter(([, req]) => req.path === progressPath)).toHaveLength(2)
      expect(screen.queryByRole('region', { name: '当前微信任务' })).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('discards an in-flight response after changing connections', async () => {
    let finish: (snapshot: typeof progress) => void = () => {}
    api.mockResolvedValueOnce(paired).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce(paired)
    render(<WechatNative />)
    await screen.findByText('工作状态提示')
    toggleProgress(true)
    setOwner('test-b')
    await act(async () => finish(progress))
    const collapsed = (await screen.findByText('工作状态提示')).closest('details')!
    expect(collapsed.open).toBe(false)
    expect(screen.queryByText('正在查询资料')).toBeNull()
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-b', profile: 'default' }, expect.objectContaining({ path: statusPath + '?profile=default' }))
  })
})

const ownerMcpPath = '/api/plugins/wechat_native/delivery/mcp?profile=default'
const mcpOff = { enabled: false, binding_token: 'a'.repeat(64) }
const mcpOn = { enabled: true, binding_token: 'b'.repeat(64) }

function toggleMcp(open: boolean) {
  const panel = screen.getByText('独立 MCP 客户端').closest('details')!
  panel.open = open
  fireEvent(panel, new Event('toggle'))
}

describe('independent WeChat MCP credential', () => {
  it('shows a new token once and revokes it using the last revision, never the credential itself', async () => {
    const token = 'c'.repeat(64)
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(mcpOff)
      .mockResolvedValueOnce({ ...mcpOn, token }).mockResolvedValueOnce(mcpOn).mockResolvedValueOnce(mcpOff)
    render(<WechatNative />)
    await screen.findByText('独立 MCP 客户端')
    expect(api.mock.calls).toHaveLength(1)
    toggleMcp(true)
    fireEvent.click(await screen.findByRole('button', { name: '生成凭据' }))
    await screen.findByText('已签发凭据')
    const field = screen.getByLabelText('独立 MCP 凭据') as HTMLInputElement
    expect(field.value).toBe(token)
    expect(field.type).toBe('password')
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({
      path: ownerMcpPath, method: 'POST', body: { binding_token: mcpOff.binding_token, action: 'issue' }
    }))
    toggleMcp(false)
    expect(field.value).toBe('')
    toggleMcp(true)
    await screen.findByText('已签发凭据')
    expect(screen.queryByDisplayValue(token)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '撤销凭据' }))
    await screen.findByText('未签发凭据')
    expect(api).toHaveBeenLastCalledWith({ connectionId: 'test-a', profile: 'default' }, expect.objectContaining({
      path: ownerMcpPath, method: 'POST', body: { binding_token: mcpOn.binding_token, action: 'revoke' }
    }))
    expect(JSON.stringify(api.mock.calls)).not.toContain(token)
  })

  it('never exposes a late credential after changing profiles', async () => {
    let complete: (value: typeof mcpOn & { token: string }) => void = () => {}
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(mcpOn)
      .mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
    render(<WechatNative />)
    await screen.findByText('独立 MCP 客户端')
    toggleMcp(true)
    fireEvent.click(await screen.findByRole('button', { name: '更换凭据' }))
    setOwner('test-b', 'friend')
    await act(async () => complete({ ...mcpOn, token: 'e'.repeat(64) }))
    expect(screen.queryByText('独立 MCP 客户端')).toBeNull()
    expect(screen.queryByLabelText('独立 MCP 凭据')).toBeNull()
    expect(api.mock.calls).toHaveLength(3)
  })

  it('does not automatically repeat a mutation or display untrusted response text', async () => {
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(mcpOn).mockRejectedValueOnce(new Error('private detail'))
    render(<WechatNative />)
    await screen.findByText('独立 MCP 客户端')
    toggleMcp(true)
    fireEvent.click(await screen.findByRole('button', { name: '更换凭据' }))
    await screen.findByText('未能核实操作结果，请刷新凭据状态。')
    expect(screen.queryByText(/private detail/)).toBeNull()
    expect(api.mock.calls.filter(([, req]) => req.method === 'POST')).toHaveLength(1)
  })
})

const groupPath = '/api/plugins/wechat_native/rooms/'
const roomScope = 'a'.repeat(64)
const group = { room: '123@chatroom', nickname: '星河', profile: 'group-public', model: 'cheap' }
const groupState = {
  room_scope: roomScope, rooms: [group], friends_enabled: false, owner_dm_only: false,
  online: true, admin: 'owner', profile: 'default', profiles: ['default', 'friend', 'group-public', 'other-group', 'spare'],
  available: ['spare'], reserved: { friend: 'wx_friend', 'group-public': group.room, 'other-group': '555@chatroom' },
  bindings: [{ profile: 'friend', wxid: 'wx_friend' }]
}
const emptyPermissions = { ready: true, message: '', tools: [], mcp: [] }
const resource = { name: 'shiyun_uc', host: '10.0.0.2:8766', fingerprint: 'b'.repeat(64), insecure_lan: true,
  eligible: true, approved: false, protocol: 'auto', download_origins: ['http://10.0.0.2:8081'] }
const grantEditor = { room_scope: roomScope, room: group.room, profile: group.profile }

function groupRequests() {
  return api.mock.calls.filter(([, req]) => req.path.startsWith(groupPath))
    .map(([owner, req]) => [owner, req.method, req.path.slice(groupPath.length), req.body])
}

async function openGroupServices() {
  rest.mockResolvedValue(groupState)
  render(<WechatNative />)
  fireEvent.click(await screen.findByRole('button', { name: '群资源服务' }))
  await screen.findByRole('button', { name: '自定义添加（高级）' })
}

it('refreshes agent names after a friend binding succeeds', async () => {
  api.mockResolvedValueOnce(paired)
  const initial = { ...groupState, friends_enabled: true, bindings: [] }
  rest.mockImplementation((_plugin, path) => {
    if (path === '/contacts') return { items: [{ is_friend: true, target: { type: 'contact', id: 'wx_friend' }, remark: 'Friend' }] }
    if (path === '/bind') return { profile: 'friend' }
    return initial
  })
  render(<WechatNative />)
  const search = await screen.findByLabelText('搜索微信好友')
  fireEvent.change(search, { target: { value: 'wx_friend' } })
  fireEvent.keyDown(search, { key: 'Enter' })
  fireEvent.click(await screen.findByRole('button', { name: '授权' }))
  expect(refreshProfiles).not.toHaveBeenCalled()
  fireEvent.click(await screen.findByRole('button', { name: '确认授权' }))
  await screen.findByText('已保存好友与智能体的绑定。')
  await waitFor(() => expect(refreshProfiles).toHaveBeenCalledTimes(1))
  await waitFor(() => expect(refreshFleetRoster).toHaveBeenCalledWith({ force: true }))
})

describe('Dedicated WeChat group profiles', () => {
  const owner = { connectionId: 'test-a', profile: 'default' }

  it('keeps same-name rooms across pages, filters reserved agents and binds only the selected group', async () => {
    api.mockResolvedValueOnce(paired)
      .mockResolvedValueOnce({ items: [{ room: '111@chatroom', nickname: '星河' }], next_cursor: 'more' })
      .mockResolvedValueOnce({ items: [group, { room: 'friend', nickname: 'secret' }], next_cursor: '' })
      .mockResolvedValueOnce({ profile: group.profile })
    rest.mockResolvedValueOnce({ ...groupState, rooms: [] }).mockResolvedValue(groupState)
    render(<WechatNative />)
    const panel = within(await screen.findByRole('region', { name: '微信群授权' }))
    fireEvent.change(panel.getByLabelText('搜索微信群'), { target: { value: '星河' } })
    fireEvent.click(panel.getByRole('button', { name: '搜索群聊' }))
    fireEvent.click(await panel.findByRole('button', { name: '加载更多群聊' }))
    await panel.findByText('123@chatroom')
    expect(panel.getByText('111@chatroom')).toBeTruthy()
    expect(panel.queryByText('secret')).toBeNull()
    fireEvent.click(panel.getAllByRole('button', { name: '授权此群' })[1])
    const agents = panel.getByRole('combobox', { name: '群专属档案' }) as HTMLSelectElement
    expect([...agents.options].map(option => option.value)).toEqual(['', 'group-public', 'spare'])
    fireEvent.change(panel.getByLabelText('群模型 ID'), { target: { value: 'cheap' } })
    fireEvent.click(panel.getByRole('button', { name: '开启群智能体' }))
    await panel.findByRole('button', { name: '群资源服务' })
    expect(groupRequests()).toEqual([
      [owner, 'POST', 'search?profile=default', { q: '星河', cursor: '', room_scope: roomScope }],
      [owner, 'POST', 'search?profile=default', { q: '星河', cursor: 'more', room_scope: roomScope }],
      [owner, 'POST', 'bind?profile=default', { ...grantEditor, profile: '', model: 'cheap' }]
    ])
    fireEvent.click(screen.getByRole('button', { name: '工具与 MCP' }))
    const friends = await screen.findByLabelText('检查好友智能体权限') as HTMLSelectElement
    expect([...friends.options].map(option => option.value)).toEqual(['friend', 'spare'])
  })

  it('allows model changes and revocation while the phone is offline, without a new grant', async () => {
    const offline = { ...groupState, online: false }
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce({ model: 'alt' }).mockResolvedValueOnce({ revoked: true })
    rest.mockResolvedValueOnce(offline).mockResolvedValueOnce({ ...offline, rooms: [{ ...group, model: 'alt' }] })
      .mockResolvedValueOnce({ ...offline, rooms: [] })
    render(<WechatNative />)
    const panel = within(await screen.findByRole('region', { name: '微信群授权' }))
    expect((panel.getByLabelText('搜索微信群') as HTMLInputElement).disabled).toBe(true)
    fireEvent.click(panel.getByRole('button', { name: '切换模型' }))
    fireEvent.change(panel.getByLabelText('群模型 ID'), { target: { value: 'alt' } })
    fireEvent.click(panel.getByRole('button', { name: '保存群模型' }))
    await panel.findByText('alt')
    fireEvent.click(panel.getByRole('button', { name: '撤销群授权' }))
    fireEvent.click(panel.getByRole('button', { name: '确认撤销群授权' }))
    await panel.findByText('已授权 0 个群')
    expect(groupRequests()).toEqual([
      [owner, 'POST', 'model?profile=default', { ...grantEditor, model: 'alt' }],
      [owner, 'POST', 'revoke?profile=default', grantEditor]
    ])
  })

  it('links owner resources without exposing credentials', async () => {
    const imported = { ...resource, imported: true }
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce({ ...emptyPermissions, available: [imported] })
      .mockResolvedValueOnce({ ...emptyPermissions, mcp: [{ ...imported, approved: true }] })
    await openGroupServices()
    expect(screen.queryByLabelText('服务地址')).toBeNull()
    expect(screen.queryByLabelText('Bearer 凭据')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '绑定并放行 shiyun_uc' }))
    await screen.findByRole('button', { name: '撤销放行 shiyun_uc' })
    expect(screen.queryByRole('button', { name: '替换 shiyun_uc' })).toBeNull()
    expect(groupRequests().at(-1)).toEqual([owner, 'POST', 'link?profile=default',
      { ...grantEditor, server: resource.name, fingerprint: resource.fingerprint }])
  })

  it('saves manual connections with a separate approval', async () => {
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(emptyPermissions)
      .mockResolvedValueOnce({ ...emptyPermissions, mcp: [resource] })
      .mockResolvedValueOnce({ ...emptyPermissions, mcp: [{ ...resource, approved: true }] })
    await openGroupServices()
    fireEvent.click(screen.getByRole('button', { name: '自定义添加（高级）' }))
    fireEvent.change(screen.getByLabelText('服务类型'), { target: { value: resource.name } })
    fireEvent.change(screen.getByLabelText('服务地址'), { target: { value: 'http://10.0.0.2:8766/mcp' } })
    fireEvent.change(screen.getByLabelText('额外下载地址'), { target: { value: 'http://10.0.0.2:8081' } })
    const token = screen.getByLabelText('Bearer 凭据') as HTMLInputElement
    expect(token.type).toBe('password')
    fireEvent.change(token, { target: { value: exampleToken } })
    fireEvent.submit(token.form!)
    const approve = await screen.findByRole('button', { name: '放行 shiyun_uc' })
    expect(token.value).toBe('')
    expect(groupRequests()).toHaveLength(2)
    expect(screen.getByText(/HTTP 明文传输凭据/)).toBeTruthy()
    fireEvent.click(approve)
    fireEvent.click(screen.getByRole('button', { name: '确认放行' }))
    await screen.findByRole('button', { name: '撤销放行 shiyun_uc' })
    expect(groupRequests()).toEqual([
      [owner, 'POST', 'permissions?profile=default', grantEditor],
      [owner, 'POST', 'configure?profile=default', { ...grantEditor, server: 'shiyun_uc', remove: false,
        protocol: 'auto', token: exampleToken, url: 'http://10.0.0.2:8766/mcp', ca: '', ca_pem: '',
        download_origins: ['http://10.0.0.2:8081'], fingerprint: '' }],
      [owner, 'POST', 'mcp?profile=default', { ...grantEditor, server: resource.name,
        fingerprint: resource.fingerprint, approved: true }]
    ])
  })

  it('drops credentials when switching to anonymous AList and never replays an uncertain save', async () => {
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(emptyPermissions)
      .mockRejectedValueOnce(Object.assign(new Error(exampleToken), { body: JSON.stringify({ detail: exampleToken }) }))
    await openGroupServices()
    fireEvent.click(screen.getByRole('button', { name: '自定义添加（高级）' }))
    fireEvent.change(screen.getByLabelText('服务地址'), { target: { value: 'https://10.0.0.2:18876/mcp' } })
    expect((screen.getByLabelText('协议模式') as HTMLSelectElement).value).toBe('legacy')
    fireEvent.change(screen.getByLabelText('CA 证书路径'), { target: { value: '/profiles/group-public/mcp-ca/test.pem' } })
    fireEvent.change(screen.getByLabelText('Bearer 凭据'), { target: { value: exampleToken } })
    fireEvent.change(screen.getByLabelText('服务类型'), { target: { value: 'alist_guest' } })
    expect(screen.queryByLabelText('Bearer 凭据')).toBeNull()
    expect(screen.queryByLabelText('CA 证书路径')).toBeNull()
    fireEvent.change(screen.getByLabelText('服务地址'), { target: { value: 'http://10.0.0.2:5279' } })
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }))
    await screen.findByText(/操作结果尚未核实/)
    expect(screen.queryByText(exampleToken)).toBeNull()
    expect(groupRequests()[1]).toEqual([owner, 'POST', 'configure?profile=default', {
      ...grantEditor, server: 'alist_guest', token: '', url: 'http://10.0.0.2:5279', ca: '', ca_pem: '',
      protocol: 'auto', remove: false, download_origins: [], fingerprint: ''
    }])
    expect(groupRequests()).toHaveLength(2)
  })

  it('rejects mixed PEM files locally and submits only the chosen group CA for server verification', async () => {
    api.mockResolvedValueOnce(paired).mockResolvedValueOnce(emptyPermissions)
      .mockResolvedValueOnce({ ...emptyPermissions, mcp: [
        { ...resource, name: 'tg_channels', protocol: 'legacy', has_ca: true, insecure_lan: false }
      ] })
    await openGroupServices()
    fireEvent.click(screen.getByRole('button', { name: '自定义添加（高级）' }))
    fireEvent.change(screen.getByLabelText('服务地址'), { target: { value: 'https://10.0.0.2:18876/mcp' } })
    fireEvent.change(screen.getByLabelText('Bearer 凭据'), { target: { value: exampleToken } })
    const input = screen.getByLabelText('上传 CA 证书')
    const publicBlock = '-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n'
    const mixed = new File([publicBlock, '-----BEGIN PRIVATE KEY-----\n'], 'bad.pem')
    fireEvent.change(input, { target: { files: [mixed] } })
    await screen.findByText(/不能包含私钥/)
    expect((screen.getByRole('button', { name: '保存配置' }) as HTMLButtonElement).disabled).toBe(true)
    expect(groupRequests()).toHaveLength(1)
    fireEvent.change(input, { target: { files: [new File([publicBlock], 'ca.crt')] } })
    await screen.findByText(/已选择公开证书/)
    expect(screen.queryByLabelText('CA 证书路径')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }))
    await screen.findByText(/已配置 CA/)
    expect(groupRequests()[1]).toEqual([owner, 'POST', 'configure?profile=default', {
      ...grantEditor, server: 'tg_channels', token: exampleToken, url: 'https://10.0.0.2:18876/mcp', ca: '',
      ca_pem: publicBlock, protocol: 'legacy', remove: false, download_origins: [], fingerprint: ''
    }])
    expect(JSON.stringify(groupRequests())).not.toContain('PRIVATE KEY')
  })

  it('ignores late results when the owner switches to another agent', async () => {
    let finish: (result: unknown) => void = () => {}
    api.mockResolvedValueOnce(paired).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    rest.mockResolvedValue(groupState)
    render(<WechatNative />)
    fireEvent.click(await screen.findByRole('button', { name: '群资源服务' }))
    await waitFor(() => expect(groupRequests()).toHaveLength(1))
    setOwner('test-a', 'group-public')
    await act(async () => finish({ ...emptyPermissions, mcp: [resource] }))
    expect(screen.queryByText('shiyun_uc')).toBeNull()
    expect(screen.queryByRole('region', { name: '微信群授权' })).toBeNull()
  })
})
