import { useStore } from '@nanostores/react'

import {
  $apiRequestLocalMode,
  $apiRequestScope,
  ambientOwnerConnectionId,
  getApiRequestConnection
} from '@/api/client'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $fleetRoster, agentBackendProfile } from '@/store/fleet-roster'
import { $profileRemoteOverrides } from '@/store/profile-remote-override'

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

/** Capture the same connection and profile as the session or routine. Do not turn an identity-only
 *  local fallback into an explicit request tag, since that would bypass remote profile overrides. */
export function wechatScope(owner: Owner) {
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
  return { connectionId, key, profile, backend: backend ?? profile, eligible: profile === 'default' && (backend ?? profile) === 'default' }
}

export function useWechatScope(owner: Owner) {
  useStore($apiRequestScope)
  useStore($apiRequestLocalMode)
  useStore($connectionsRegistry)
  useStore($fleetRoster)
  useStore($profileRemoteOverrides)
  return wechatScope(owner)
}
