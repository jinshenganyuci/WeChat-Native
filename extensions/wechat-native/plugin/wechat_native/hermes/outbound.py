"""Adapt extracted Hermes attachments to a single native outbox batch."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
import re
from urllib.parse import urlsplit

from ..core.spool import Spool, Unsendable, attachment_hint

__all__ = ('Spool', 'Unsendable', 'attachment_hint', 'stage_response', 'has_media')


def has_media(extracted):
    return bool(extracted.images or extracted.media_files or extracted.local_files)


async def _snapshot(spool, *args, **kwargs):
    # A filesystem copy already running on a worker survives cancellation
    # of its waiter. Only this pre-commit worker can own the resulting file.
    task = asyncio.create_task(asyncio.to_thread(spool.snapshot, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        def discard_completed(done):
            if not done.cancelled() and done.exception() is None:
                with suppress(OSError):
                    spool.discard(Path(done.result()["path"]))
        task.add_done_callback(discard_completed)
        raise


def _commit(service, pump, ticket, parts, owned, quote):
    options = {"quote": False} if quote is False else {}
    if pump.stage_parts(ticket.event, ticket.token, parts, **options):
        return True
    for path in owned:
        service.spool.discard(path)
    return False


async def stage_response(service, ticket, event, extracted, content, *, quote=None, group_broker=None):
    """Snapshot media before Hermes releases tool artifacts. Enqueue one batch even for captions."""
    if ticket.event.get("data", {}).get("room_grant") is True:
        # Never resolve any model-provided path or URL in a public room.
        # A profile rescan can replace the plugin module in sys.modules
        # while a live adapter still holds its original ContextVar. Only
        # the broker which opened this exact turn can release the batch.
        if group_broker is None:
            return False
        try:
            return await asyncio.to_thread(group_broker.commit, service, ticket, content)
        except Exception as exc:
            group_broker.log.warning("group_attachment_failed reason=%s", type(exc).__name__)
            raise
    from ..compat.native import cache_image_from_url

    pump = service.pump
    if pump is None or await asyncio.to_thread(service.route, ticket.event) != ticket.token:
        return False
    home = service.profiles.path(ticket.profile)
    display = dict(zip(event.media_urls or [], event.media_filenames or []))
    delivered = getattr(event, "_wn_delivered_files", ()) if ticket.owner else ()
    # The Gateway may label an explicit user-facing audio attachment as
    # voice. Keep it as an ordinary document on this platform.
    document = extracted.force_document_attachments
    refs = [(p, False, document or voice is True) for p, voice in extracted.media_files]
    refs.extend((p, False, document) for p in extracted.local_files)
    refs.extend((url, True, document) for url, _ in extracted.images)
    parts = [dict(type="quote" if quote else "text", text=content)] if content else []
    seen = set()
    staged = []
    try:
        for ref, remote, as_document in refs:
            if ref in seen:
                continue
            seen.add(ref)
            try:
                if remote:
                    if urlsplit(ref).scheme != "https":
                        raise Unsendable("远程图片只支持 HTTPS 地址。")
                    ext = Path(urlsplit(ref).path).suffix.lower()
                    ref = await cache_image_from_url(ref, ext if re.fullmatch(r"\.[a-z0-9]+", ext) else ".jpg", 0)
                item = await _snapshot(service.spool, Path(ref), home, ticket.owner,
                                       filename=display.get(ref), image=remote,
                                       document=as_document)
                # The tool may have sent one of several attachments to this
                # very chat. Match immutable bytes as well as the displayed
                # filename. A changed file at the same path is a new result.
                if (item["filename"], item["sha256"]) in delivered:
                    service.spool.discard(Path(item["path"]))
                    continue
                parts.append(item)
                staged.append(Path(item["path"]))
            except Exception as exc:
                hint = attachment_hint(exc)
                parts.append(dict(type="text", text=hint))
        # Once the worker thread owns the batch, cancellation must never delete
        # bytes that may already be referenced by a committed SQLite transaction.
        owned = staged
        staged = []
        return await asyncio.to_thread(_commit, service, pump, ticket, parts, owned, quote)
    finally:
        for path in staged:
            service.spool.discard(path)
