"""Narrow operations behind the existing, authenticated group tool.

No arbitrary URLs for provider calls, disk inputs, output paths or recipients.
Only the operator's OpenAI endpoint may receive its corresponding key.
"""
from __future__ import annotations

import base64
import io
import json
import re
import time

from . import group_web, group_transport as net
from .group_transport import ResourceError

_ACTIONS = {
    "web_search": ("web", "query", "联网搜索"),
    "web_extract": ("web", "url", "提取公开网页"),
    "image_generate": ("image_gen", "prompt", "AI 画图并发回本群"),
    "vision_analyze": ("vision", "question", "识别本次发来或引用的图片"),
}
_UNAVAILABLE = "请管理员检查主档案 OpenAI 兼容服务的地址、模型和授权。"
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _provider(root):
    from ..compat.native import load_env_file
    path = root / ".env"
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ResourceError(_UNAVAILABLE)
    env = load_env_file(path)
    key = env.get("OPENAI_API_KEY", "").strip()
    base = (env.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip().rstrip("/")
    u = net._url(base)
    if (not re.fullmatch(r'[!-~]{1,2048}', key) or '$' in key or u.scheme != "https"
            or u.port not in (None, 443) or u.query or u.path not in ("", "/v1")):
        raise ResourceError(_UNAVAILABLE)
    return base if u.path else base + "/v1", key, env


def configured(root, actions):
    actions = set(actions)
    if actions & {"image_gen", "vision"}:
        try:
            _provider(root)
        except Exception:
            actions -= {"image_gen", "vision"}
    return actions


def describe(actions):
    return "、".join(f"{label} {name}({key})" for name, (action, key, label) in _ACTIONS.items()
                    if action in actions)


def _post(endpoint, key, payload, allowed):
    u, ip = group_web.destination(endpoint)
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
    net._live(allowed)
    with net._request({}, u, ip, headers=headers, body=json.dumps(payload).encode(),
                      public=True, timeout=150) as response:
        # Never follow a redirect or surface provider error bodies/headers.
        if response.status in (404, 405):
            return None
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ResourceError(_UNAVAILABLE)
        return json.loads(group_web.read(response, 28 << 20, time.monotonic() + 165, allowed))


def _pixels(data, *, input_image=False):
    from PIL import Image, ImageOps

    if not data or len(data) > 20 << 20:
        raise ResourceError("图片为空或过大，请使用较小的图片。")
    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as src:
        if src.width * src.height > 16000000:
            raise ResourceError("图片分辨率过高。")
        img = ImageOps.exif_transpose(src).convert("RGBA")
        if input_image:
            img.thumbnail((2048, 2048))
        img.info.clear()
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        if buf.tell() > 20 << 20:
            raise ResourceError("图片过大，请降低分辨率。")
        return buf.getvalue()


def _model(env, key, default):
    value = env.get(key) or default
    if not _MODEL.fullmatch(value):
        raise ResourceError(_UNAVAILABLE)
    return value


def _visual(root, text, allowed, *, image=None):
    base, key, env = _provider(root)
    if image is None:
        model = _model(env, "OPENAI_IMAGE_MODEL", "gpt-image-2")
        data = _post(base + "/images/generations", key, dict(model=model, prompt=text, n=1), allowed)
        if data is None:
            # Some compatible gateways expose only Responses. Only a missing
            # endpoint can fall back; never retry an ambiguous paid request.
            data = _post(base + "/responses", key, {
                "model": _model(env, "WN_GROUP_VISION_MODEL", "gpt-5.4-mini"),
                "input": text, "store": False, "tools": [{"type": "image_generation"}],
                "tool_choice": {"type": "image_generation"}}, allowed)
            encoded = next(x["result"] for x in data["output"] if x["type"] == "image_generation_call")
        else:
            encoded = data["data"][0]["b64_json"]
        return _pixels(base64.b64decode(encoded, validate=True))
    model = _model(env, "WN_GROUP_VISION_MODEL", "gpt-5.4-mini")
    inline = "data:image/png;base64," + base64.b64encode(_pixels(image, input_image=True)).decode()
    content = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": inline}}]
    data = _post(base + "/chat/completions", key,
                 {"model": model, "messages": [{"role": "user", "content": content}]}, allowed)
    if data is None:
        content = [{"type": "input_text", "text": text}, {"type": "input_image", "image_url": inline}]
        data = _post(base + "/responses", key,
                     {"model": model, "store": False, "input": [{"role": "user", "content": content}]}, allowed)
        answer = next(part["text"] for item in data["output"] for part in item.get("content", [])
                      if part["type"] == "output_text")
    else:
        answer = data["choices"][0]["message"]["content"]
    if not isinstance(answer, str) or not answer.strip() or key in answer:
        raise ResourceError(_UNAVAILABLE)
    return {"analysis": answer[:10000]}


def run(turn, name, args):
    action, field, _ = _ACTIONS.get(name, (None, None, None))
    if (action is None or type(args) is not dict or set(args) != {field}
            or not isinstance(args[field], str) or not 0 < len(args[field].strip()) <= 8000):
        raise ResourceError("请空参数调用查看本群操作及参数。")
    profiles = turn.service.profiles

    def allowed():
        return (turn.live(calling=True) and action in profiles.group_actions(turn.ticket.profile))

    net._live(allowed)
    value = args[field].strip()
    if action == "web":
        result = (group_web.search if name == "web_search" else group_web.extract)(value, allowed)
    else:
        image = None
        if action == "vision":
            if not turn.ticket.pictures:
                raise ResourceError("请在本次提问中附上图片，或引用图片并 @ 机器人。")
            image = turn.ticket.pictures[-1]
        try:
            result = _visual(profiles.root, value, allowed, image=image)
        except Exception:
            raise ResourceError(("画图" if image is None else "识图") + "服务未返回有效结果。" + _UNAVAILABLE) from None
    net._live(allowed)
    if action == "image_gen":
        part = turn.service.spool.receive("绘图.png", len(result), lambda stream: stream.write(result))
        if part["type"] != "image":
            turn.discard(part)
            raise ResourceError("未取得有效图片。")
        return turn.stage(None, None, part, allowed, {})
    return result
