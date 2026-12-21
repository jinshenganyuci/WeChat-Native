"""Mounted under the authenticated Hermes dashboard. No separate web listener."""
import importlib.util
import json
from starlette.concurrency import run_in_threadpool
import os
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
from _wn_dashboard.service import Service, AccessError, PhoneError
from _wn_dashboard.access import _person, _label
from _wn_dashboard.activation import enabled, configured
from _wn_dashboard.dispatch import owner_id
from _wn_dashboard import pairing_manager as manager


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
    if not change.q.strip() or any(ord(c) < 32 for c in change.q):
        raise HTTPException(400, "请提供好友或群聊搜索词")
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
    result = {"items": items, "restricted": os.environ.get("WN_DELIVERY_SCOPE") != "confirmed"}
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
router.include_router(business)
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
