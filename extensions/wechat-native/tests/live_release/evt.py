import datetime
import json
import sys
from pathlib import Path as P


def evt(tag, sender="owner", mode="at", room="101@chatroom"):
    events = P("tmp/events")
    n = 1 + len(events.read_text().splitlines()) if events.exists() else 1
    at = mode in ("at", "quote", "qfile", "qimage")
    dm = mode == "dm"
    data = dict(
        direction="incoming",
        sender_id=sender,
        message_id=str(110000 + n),
        kind="text",
        conversation=dict(type="contact", id=sender) if dm else dict(type="room", id=room),
        text=("@小助手\u2005" if at else "") + ("LAB_" + tag if not tag.startswith("/") else tag),
        native_mentions=["bot"] if at else [],
        mentions_verified=at,
        mentions_self=at,
        mentions_all=False,
    )
    if tag.startswith("CAP_"):
        data["text"] += " 你能干啥，接入了什么 MCP？"
    if not dm:
        data.update(room_grant=True)
    if mode in ("quote", "ownerquote", "userquote"):
        data.update(
            kind="quote", quoted=dict(available=True, kind="text", text="QUOTED_TEXT", message_id="100100")
        )
        if mode == "ownerquote":
            data.update(owner_bot_quote="100100")
    if mode in ("qfile", "qimage"):
        data.update(
            kind="quote", quoted=dict(available=True, kind="image" if mode == "qimage" else "file", message_id="100099"), quoted_media=True
        )
    e = dict(
        type="message",
        seq=n,
        binding=json.loads(P("tmp/binding.json").read_text()),
        event_id="ev_" + str(n),
        data=data,
        occurred_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
    )
    with events.open("a") as f:
        print(json.dumps(e, ensure_ascii=False), file=f)
    print(e["occurred_at"], n, sender, mode, tag, flush=True)


if __name__ == "__main__":
    evt(*sys.argv[1:])
