"""Mounted under the authenticated Hermes dashboard. No separate web listener."""
import importlib.util
import json
import os
from starlette.concurrency import run_in_threadpool
from pathlib import Path
import re
import sys
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

# Hermes loads the dashboard module by file, outside the plugin package.
root = Path(__file__).resolve().parents[1]
package = "_wn_dashboard"
if package not in sys.modules:
    spec = importlib.util.spec_from_file_location(package, root / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[package] = module
    spec.loader.exec_module(module)
# The dashboard API and the gateway execute the same signed business modules.
# The recovery router and loader remain image-owned. UI or host changes alter
# the fixed contract and therefore require a new image.
try:
    from _wn_dashboard.updates.loader import activate as _activate_signed
    _owner_home = os.environ.get("WN_OWNER_HOME")
    if _owner_home:
        _activate_signed(package, Path(_owner_home))
except Exception:
    # Dashboard discovery stays available for recovery if a staged release
    # cannot be loaded in this process.
    pass
from _wn_dashboard.hermes.service import Service, AccessError, PhoneError
from _wn_dashboard.hermes.rooms import room_session as _room_session
from _wn_dashboard.core.access import _person, _label
from _wn_dashboard.hermes.activation import enabled, configured, pairing
from _wn_dashboard.hermes.progress_store import ProgressStore, validate_settings
from _wn_dashboard.hermes.dispatch import owner_id
from _wn_dashboard.hermes import delivery_policy, mcp_auth, pairing_manager as manager


def scope(request: Request, response: Response):
    private = {"Cache-Control": "no-store"}
    if not enabled():
        raise HTTPException(404, "WeChat Native 未启用", headers=private)
    if request.query_params.getlist("profile") not in ([], ["default"]):
        raise HTTPException(403, "仅允许在主智能体 default 下管理", headers=private)
    if request.method != "GET" and request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "需要 JSON", headers=private)
    if not configured():
        raise HTTPException(503, "手机尚未完成配对，或设备配置不可用", headers=private)
    response.headers["Cache-Control"] = "no-store"
    try:
        yield
    except AccessError as exc:
        raise HTTPException(409, str(exc), headers=private) from None
    except PhoneError:
        raise HTTPException(503, "手机通道未就绪，或绑定已变化", headers=private) from None


business = APIRouter(dependencies=[Depends(scope)])


class Person(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    wxid: str = Field(min_length=1, max_length=128)


class Assignment(Person):
    profile: str = Field(default="", max_length=128)


class FriendLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    q: str = Field(min_length=1, max_length=128)


class Lookup(FriendLookup):
    q: str = Field(default="", max_length=256)
    cursor: str = Field(default="", max_length=256)


class MCPDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    agent: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    server: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    approved: bool


# Explicit projections keep the server configuration, launch command and credentials
# out of the WebUI response even if the policy layer later grows additional fields.
class MCPView(BaseModel):
    name: str
    host: str
    fingerprint: str
    eligible: bool
    approved: bool


class PermissionsView(BaseModel):
    tools: list[str]
    mcp: list[MCPView]
    ready: bool
    message: str


@business.get("/state")
def state():
    return Service().state()


@business.post("/contacts")
def contacts(change: FriendLookup):
    if not change.q.strip() or any(ord(c) < 32 for c in change.q):
        raise HTTPException(400, "请提供好友搜索词")
    service = Service()
    # Do not expose room membership or raw contact metadata in the grant picker.
    page = service.phone.contacts(change.q.strip(), limit=100)
    items = []
    for row in page["items"]:
        target = row["target"]
        if row.get("is_friend") is True and target.get("type") == "contact" and _person(target.get("id")):
            items.append({"target": {"type": "contact", "id": target["id"]}, "is_friend": True,
                          "nickname": _label(row.get("nickname")), "remark": _label(row.get("remark"))})
    return {"items": items}


@business.post("/delivery/targets")
def delivery_targets(change: Lookup):
    service = Service()
    admin = owner_id(service)
    page = service.phone.contacts(change.q.strip(), cursor=change.cursor, limit=50)
    items = []
    for row in page["items"]:
        target = row["target"]
        kind, ident = target.get("type"), target.get("id")
        friend = kind == "contact" and _person(ident) and row.get("is_friend") is True
        room = kind == "room" and isinstance(ident, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}@chatroom", ident)
        if friend or room:
            items.append({"target": {"type": kind, "id": ident}, "is_friend": friend,
                          "nickname": _label(row.get("nickname")), "remark": _label(row.get("remark"))})
    if not admin or owner_id(service) != admin:
        raise HTTPException(403, "管理员已变更")
    result = {"items": items, "restricted": not delivery_policy.external_allowed(service, admin)}
    if page.get("next_cursor"):
        result["next_cursor"] = page["next_cursor"]
    return result


@business.post("/owner")
def owner(change: Person):
    return {"profile": Service().access.owner(change.wxid)}


@business.post("/bind")
def bind(change: Assignment):
    return {"profile": Service().access.bind(change.wxid, change.profile)}


@business.post("/revoke")
def revoke(change: Person):
    Service().access.revoke(change.wxid)
    return {"revoked": True}


@business.get("/permissions", response_model=PermissionsView)
def permissions(request: Request, agent: str = Query(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")):
    # 'profile' always denotes the requesting Hermes principal, never the candidate.
    if request.query_params.getlist("agent") != [agent]:
        raise HTTPException(400, "每次只能检查一个智能体")
    return Service().access.permissions(agent)


@business.post("/permissions/mcp", response_model=PermissionsView)
def mcp(change: MCPDecision):
    decision = (change.server, change.fingerprint, change.approved)
    return Service().access.permissions(change.agent, approval=decision)


# Bundled dashboard routes receive Hermes authentication before this router.
# Only enrollment is available before activation, and only at the owner root.
_PRIVATE = {'Cache-Control': 'no-store'}


def pairing_scope(request: Request, response: Response):
    response.headers.update(_PRIVATE)
    if list(request.query_params.multi_items()) != [('profile', 'default')]:
        raise HTTPException(403, 'not_owner', headers=_PRIVATE)
    if request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(403, 'not_owner', headers=_PRIVATE)
    if request.method == 'POST' and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, 'invalid_request', headers=_PRIVATE)
    try:
        manager.owner_home()
        yield
    except manager.client.PairingError as exc:
        raise HTTPException(409, exc.code, headers=_PRIVATE) from None
    except manager.Problem as exc:
        raise HTTPException(409, str(exc), headers=_PRIVATE) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, 'pairing_unavailable', headers=_PRIVATE) from None


router = APIRouter()
setup = APIRouter(prefix='/pairing', dependencies=[Depends(pairing_scope)])


async def _fields(request, **types):
    # Avoid FastAPI validation detail containing untrusted request bodies.
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result
    try:
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 1024:
                raise ValueError
            data.extend(chunk)
        obj = json.loads(data.decode(), object_pairs_hook=unique)
        if (type(obj) is not dict or obj.keys() != types.keys()
                or any(type(obj[k]) is not kind for k, kind in types.items())):
            raise ValueError
        return obj
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(400, 'invalid_request', headers=_PRIVATE) from None


def _progress_owner(request: Request):
    sites = request.headers.getlist('sec-fetch-site')
    origins = request.headers.getlist('origin')
    base = request.base_url
    if (list(request.query_params.multi_items()) != [('profile', 'default')]
            or sites not in ([], ['none'], ['same-origin']) or len(origins) > 1
            or (origins and sites != ['same-origin'] and origins != [f'{base.scheme}://{base.netloc}'])):
        raise HTTPException(403, 'not_owner', headers=_PRIVATE)


def _delivery_snapshot(**change):
    try:
        return delivery_policy.snapshot(Service(), **change)
    except delivery_policy.PolicyError as exc:
        detail = str(exc)
        raise HTTPException(503 if detail == 'delivery_policy_unavailable' else 409, detail, headers=_PRIVATE) from None


@business.get('/delivery/policy', dependencies=[Depends(_progress_owner)])
def get_delivery_policy():
    return _delivery_snapshot()


@business.post('/delivery/policy', dependencies=[Depends(_progress_owner)])
async def save_delivery_policy(request: Request):
    fields = await _fields(request, binding_token=str, enabled=bool)
    return await run_in_threadpool(_delivery_snapshot, **fields)


def _mcp_owner(request: Request):
    from _wn_dashboard.compat import native
    _progress_owner(request)
    # Only the signed-in Webapp, Desktop or private plugin-host IPC should
    # issue a bearer credential, never an agent turn or a delegated process.
    if not native.admitted_for_sensitive_route(request) or not mcp_auth.standalone_context():
        raise HTTPException(403, 'not_owner', headers=_PRIVATE)
    try:
        manager.owner_home()
    except manager.Problem:
        raise HTTPException(403, 'not_owner', headers=_PRIVATE) from None


def _mcp_snapshot(**change):
    try:
        view = mcp_auth.snapshot(Service(), **change)
        # The raw credential is shown only on the owner's issuance response.
        # Never project the stored record, a previous token or arbitrary metadata.
        result = {'enabled': view['enabled'], 'binding_token': view['binding_token']}
        if change.get('action') == 'issue':
            result['token'] = view['token']
        return result
    except mcp_auth.PolicyError as exc:
        if str(exc) == 'mcp_authorization_changed':
            raise HTTPException(409, 'mcp_authorization_changed', headers=_PRIVATE) from None
    except (AccessError, PhoneError, KeyError, TypeError, OSError, ValueError, RuntimeError):
        pass
    raise HTTPException(503, 'mcp_authorization_unavailable', headers=_PRIVATE)


@business.get('/delivery/mcp', dependencies=[Depends(_mcp_owner)])
def get_owner_mcp():
    return _mcp_snapshot()


@business.post('/delivery/mcp', dependencies=[Depends(_mcp_owner)])
async def change_owner_mcp(request: Request):
    fields = await _fields(request, binding_token=str, action=str)
    if fields['action'] not in ('issue', 'revoke') or not re.fullmatch('[0-9a-f]{64}', fields['binding_token']):
        raise HTTPException(400, 'invalid_request', headers=_PRIVATE)
    return await run_in_threadpool(_mcp_snapshot, **fields)


def _progress_snapshot(settings=None):
    try:
        # Pairing is local validation only. Polling progress never queries
        # phone status, opens the inbox or touches another agent's profile.
        _, state_dir, phone = pairing()
        if not phone._active():
            raise ValueError('inactive_binding')
        store = ProgressStore(state_dir, phone.binding)
        if settings is not None:
            store.save(settings)
        result = store.snapshot()
        if not phone._active():
            raise ValueError('inactive_binding')
        return result
    except (KeyError, OSError, PhoneError, RuntimeError, TypeError, ValueError,
            manager.client.PairingError):
        raise HTTPException(503, 'progress_unavailable', headers=_PRIVATE) from None


@business.get('/progress', dependencies=[Depends(_progress_owner)])
def get_progress():
    return _progress_snapshot()


@business.post('/progress', dependencies=[Depends(_progress_owner)])
async def save_progress(request: Request):
    fields = await _fields(request, dm_mode=str, group_mode=str, delay_seconds=int,
                           interval_seconds=int, show_stage=bool, quote_groups=bool, typing=bool)
    try:
        settings = validate_settings(fields)
    except ValueError:
        raise HTTPException(400, 'invalid_request', headers=_PRIVATE) from None
    return await run_in_threadpool(_progress_snapshot, settings)


def _session_room_name(session_id, agent):
    try:
        service = Service()
        phone, access = service.phone, service.access
        identity = access.room_session_identity(agent)
        if not identity or not phone._active():
            return None
        room = _room_session(agent, session_id, identity)
        if not room:
            return None
        # This directory search is a substring search. Only an exact match can
        # supply a label, and neither the lookup ID nor other rows leave here.
        page = phone.contacts(q=room, limit=200)
        for row in page['items']:
            if row.get('target') != {'type': 'room', 'id': room}:
                continue
            if not phone._active() or access.room_session_identity(agent) != identity:
                return None
            for field in ('nickname', 'remark'):
                name = _label(row.get(field)).strip()
                if name and room.casefold() not in name.casefold():
                    return name
            break
    except (AccessError, PhoneError):
        pass
    return None


@business.post('/session-room')
async def session_room(request: Request):
    if (list(request.query_params.multi_items()) != [('profile', 'default')]
            or request.headers.get('sec-fetch-site') == 'cross-site'):
        raise HTTPException(403, 'not_owner', headers=_PRIVATE)
    fields = await _fields(request, session_id=str, agent=str)
    if (not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', fields['session_id'])
            or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', fields['agent'])):
        raise HTTPException(400, 'invalid_request', headers=_PRIVATE)
    name = await run_in_threadpool(_session_room_name, **fields)
    return {'name': name}


router.include_router(business)


@setup.get('')
def pairing_status():
    return manager.status()


@setup.post('/connect')
async def pair(request: Request):
    fields = await _fields(request, address=str, token=str)
    return await run_in_threadpool(manager.connect, **fields)


@setup.post('/switch')
async def switch(request: Request):
    fields = await _fields(request, enabled=bool)
    return await run_in_threadpool(manager.switch, **fields)


@setup.post('/disconnect')
async def unpair(request: Request):
    await _fields(request)
    return await run_in_threadpool(manager.disconnect)


router.include_router(setup)


# Recovery stays available even if the installed platform fails to start. Keep
# this router on the image's authenticated control plane, not in the payload.
updates = APIRouter(prefix='/updates', dependencies=[Depends(_mcp_owner), Depends(pairing_scope)])


def _update(action, **fields):
    from _wn_dashboard.updates import control
    try:
        return control.operation(manager.owner_home(), action, **fields)
    except control.UpdateError as exc:
        raise HTTPException(409, str(exc), headers=_PRIVATE) from None
    except Exception:
        raise HTTPException(503, '无法读取或保存插件版本，请检查主档案存储和文件权限。', headers=_PRIVATE) from None


@updates.get('/status')
def update_status():
    return _update('status')


@updates.post('/check')
async def update_check(request: Request):
    await _fields(request)
    return await run_in_threadpool(_update, 'check')


async def _change(request, action, **extra):
    args = await _fields(request, expected=str, **extra)
    if (not re.fullmatch(r'[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}', args['expected'])
            or ('revision' in args and not re.fullmatch('[0-9a-f]{40}', args['revision']))):
        raise HTTPException(400, 'invalid_request', headers=_PRIVATE)
    return await run_in_threadpool(_update, action, **args)


@updates.post('/install')
async def update_install(request: Request):
    return await _change(request, 'install', revision=str)


@updates.post('/rollback')
async def update_rollback(request: Request):
    return await _change(request, 'rollback')


router.include_router(updates)
