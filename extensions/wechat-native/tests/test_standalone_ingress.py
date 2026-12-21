"""Verify the native default identity without granting friends a fallback."""
import asyncio
from enum import Enum
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


class FixturePlatform(Enum):
    WECHAT = "wechat_native"


@unittest.skipUnless(os.environ.get("WECHAT_NATIVE_TEST_HERMES") == "1", "requires the offline Hermes image")
class StandaloneIngressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from wechat_native.adapter import NativeAdapter

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        scoped = patch.multiple("hermes_constants", get_default_hermes_root=lambda: self.home,
                               get_process_hermes_home=lambda: self.home, get_hermes_home=lambda: self.home)
        scoped.start()
        self.addCleanup(scoped.stop)

        adapter = self.adapter = NativeAdapter.__new__(NativeAdapter)
        adapter.platform = FixturePlatform.WECHAT
        adapter._routing = asyncio.Lock()
        adapter.halt = threading.Event()
        adapter._tickets = {}
        adapter.service = Mock()
        adapter.service.profiles.path.return_value = self.home
        # The adapter uses real BasePlatformAdapter.build_source and the native
        # identity and provenance code. Stub only the runner's live registries.
        self.authority = object()
        runner = self.runner = SimpleNamespace(
            _primary_profile_name="default", config=SimpleNamespace(multiplex_profiles=False, profile_routes=[]),
            _profile_name_for_source=Mock(return_value=None), _transport_owner=lambda source: (adapter, None),
            _owning_profile=lambda actual, platform: (actual is adapter, None),
            _adapter_credential_fingerprint=lambda actual: None,
            reconcile_served_profiles=AsyncMock(),
            adapters={adapter.platform: adapter}, _profile_adapters={},
            session_authorities=SimpleNamespace(for_home=Mock(return_value=self.authority)),
        )
        adapter.gateway_runner = runner

    def ticket(self, profile="default", owner=True):
        from wechat_native.adapter import Delivery

        who = "fixture-owner" if owner else "fixture-friend"
        event = {"event_id": "fixture-event", "data": {"sender_id": who,
                 "conversation": {"id": who, "type": "contact"}}}
        return Delivery(event, "fixture-grant", profile, owner, "fixture-thread")

    async def test_owner_uses_native_standalone_authority_without_touching_routes(self):
        from gateway.session_identity import identity_of
        from gateway.session_ingress_context import capture_provenance, native_callback, register_transport_home

        ticket = self.ticket()
        source = await self.adapter._source(ticket)
        identity = identity_of(source)
        self.assertTrue(ticket.matches(source))
        self.assertTrue(source.role_authorized)
        self.assertIsNone(source.profile)
        self.assertFalse(identity.multiplexed)
        self.assertEqual(identity.runtime_profile, "default")
        self.assertEqual(identity.runtime_home, self.home)
        self.assertEqual(identity.authorization_home, self.home)
        self.assertIs(identity.adapter(), self.adapter)
        self.assertEqual(self.runner.config.profile_routes, [])
        self.runner.reconcile_served_profiles.assert_not_awaited()

        # Standalone provenance excludes the multiplex-only profile selector.
        register_transport_home(self.runner, None, self.home)
        event = SimpleNamespace(source=source)
        with native_callback(self.runner, event, self.home):
            provenance = capture_provenance(self.runner, event)
        self.assertEqual(provenance["runtime_home"], str(self.home))
        self.assertNotIn("transport_profile", provenance)

        self.adapter._tickets[source.message_id] = ticket
        self.adapter.service.route.return_value = ticket.token
        self.assertTrue(await self.adapter.reauthorize_native_roles(source))
        self.adapter.service.route.return_value = None
        self.assertFalse(await self.adapter.reauthorize_native_roles(source))

    async def test_standalone_rejects_friends_and_inconsistent_role_bindings(self):
        from wechat_native.access import AccessError

        for ticket in (self.ticket("guest", False), self.ticket("default", False), self.ticket("guest", True)):
            with self.subTest(profile=ticket.profile, owner=ticket.owner), self.assertRaises(AccessError):
                await self.adapter._source(ticket)
        self.adapter.service.profiles.path.assert_not_called()
        self.runner.reconcile_served_profiles.assert_not_awaited()

    async def test_standalone_refuses_other_home_missing_authority_or_named_wire_profile(self):
        from wechat_native.access import AccessError

        ticket = self.ticket()
        self.adapter.service.profiles.path.return_value = self.home / "profiles" / "guest"
        with self.assertRaises(AccessError):
            await self.adapter._source(ticket)

        self.adapter.service.profiles.path.return_value = self.home
        self.runner.session_authorities.for_home.return_value = None
        with self.assertRaises(AccessError):
            await self.adapter._source(ticket)

        self.runner.session_authorities.for_home.return_value = self.authority
        self.runner._profile_name_for_source.return_value = "default"
        with self.assertRaises(AccessError):
            await self.adapter._source(ticket)

    async def test_multiplexed_friend_requires_its_own_authority(self):
        from gateway.profile_routing import match_profile_route
        from gateway.session_identity import identity_of
        from wechat_native.access import AccessError

        ticket = self.ticket("guest", False)
        guest = self.home / "profiles" / "guest"
        guest.mkdir(parents=True)
        self.adapter.service.profiles.path.return_value = guest
        self.runner.config.multiplex_profiles = True
        self.runner.session_authorities.for_home.side_effect = lambda home: self.authority if home == self.home else None
        route = self.runner._profile_name_for_source

        def profile_for(source, adapter_profile=None):
            matched = match_profile_route(self.runner.config.profile_routes, platform=source.platform.value,
                                          user_id=source.user_id, adapter_profile=adapter_profile)
            return matched.profile if matched else None

        route.side_effect = profile_for
        self.runner._resolve_profile_home_for_source = lambda source: guest if source.profile == "guest" else self.home
        with self.assertRaises(AccessError):
            await self.adapter._source(ticket)
        self.runner.reconcile_served_profiles.assert_awaited_once_with(reason="wechat_native")
        self.assertEqual(self.runner.config.profile_routes, [])

        self.runner.session_authorities.for_home.side_effect = lambda home: self.authority
        source = await self.adapter._source(ticket)
        identity = identity_of(source)
        self.assertTrue(ticket.matches(source))
        self.assertTrue(identity.multiplexed)
        self.assertEqual(identity.runtime_home, guest)
        self.assertEqual(identity.authorization_home, self.home)
