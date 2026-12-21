#!/usr/bin/env python3
"""Install WeChat Native management, source badges and the routine recipient picker."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile

EXPECTED = {
    "index.tsx": "cc95b04e718e0b387dbb27217a7cbca549328fe7828ff50c27fefe9e2bbbd32e",
    "sheets.tsx": "d9c0696103b4e4078c1410bc0330bc75b41c4c09ae92bcba75f14969ca63cb39",
}
MESSAGING_FILES = ("WechatNative.tsx", "WechatRoomBadge.tsx", "wechat-room.css", "wechat-scope.ts")
ROUTINE_FILES = ("WechatRoutine.tsx", "wechat-routes.ts")
IMPORT = "import WechatNative from './WechatNative'"
INDEX_IMPORT = "import WechatNative, { useWechatNativeSetup } from './WechatNative'"
NATIVE_GUARD = "platform.id !== 'wechat_native' && "
MARKER = "<PlatformHint platform={platform} />"
PANEL = "{platform.id === 'wechat_native' && <WechatNative />}"
CLASSIC_SETUP = '          {wechatSetup}\n'
MANAGED_TOGGLES = {
    "index.tsx": (
        ('  const [platforms, setPlatforms] = useState<MessagingPlatformInfo[] | null>(null)',
         '  const [platforms, setPlatforms] = useState<MessagingPlatformInfo[] | null>(null)\n'
         '  const wechatSetup = useWechatNativeSetup(platforms, scopeProfile, "mx-3 my-2")'),
        ('          setPlatforms(result.platforms)',
         '          setPlatforms(result.platforms.map(p => p.id === "wechat_native" ? { ...p, name: "WeChat Native" } : p))'),
        (
        '  if (!platform) {\n    return null\n  }\n\n  return (\n    <PlatformActionBar',
        "  if (!platform || platform.id === 'wechat_native') {\n    return null\n  }\n\n  return (\n    <PlatformActionBar",
    ),),
    "sheets.tsx": (
        ('            ) : (\n              <div className="msg-sheet-card msg-toggle-card">',
         "            ) : platform.id !== 'wechat_native' ? (\n              <div className=\"msg-sheet-card msg-toggle-card\">"),
        ('              </div>\n            )}\n\n            {platform.disabled_by_relay',
         '              </div>\n            ) : null}\n\n            {platform.disabled_by_relay'),
    ),
}

# PlatformAvatar uses the brand color on platform cards. PlatformSourceGlyph
# inherits the sidebar's grey, so opt in to color only for the native adapter.
WEIXIN = "  weixin: { Icon: SiWechat, color: '#07C160', kind: 'brand' },"
GLYPH = '<Icon aria-hidden="true" className="portal-session-source-svg" title="" />'
_SIDEBAR = 'app/chat/sidebar/simplified-session-list.tsx'
_BADGE = 'function SessionSourceBadge({ source }: { source: string }) {'
_TIP = '  return (\n    <Tip label={platformLabel} onOpenChange={handleOpenChange}'
_BADGE_EDITS = (
    ("import { PlatformSourceGlyph } from '@/app/messaging/platform-icon'",
     "import { PlatformSourceGlyph } from '@/app/messaging/platform-icon'\n"
     "import { isWechatRoom, WechatRoomBadge } from '@/app/messaging/WechatRoomBadge'"),
    ('    messagingPlatform,\n    stateLabel',
     "    isWechatRoom(messagingSource, row) ? '微信群聊' : messagingPlatform,\n    stateLabel"),
    (_BADGE, 'function SessionSourceBadge({ row, source }: { row: SessionInfo; source: string }) {'),
    (_TIP, '  if (isWechatRoom(source, row)) {\n'
           '    return <WechatRoomBadge onOpenChange={handleOpenChange} row={row} />\n'
           '  }\n\n' + _TIP),
    ('<SessionSourceBadge source={messagingSource} />', '<SessionSourceBadge row={row} source={messagingSource} />'),
)
_SIDEBAR_VERSIONS = dict.fromkeys((
    '73919531f424454805d9fcdde12a42a1a39da08089236983f2c1d0313c1beeef',
    '215027f1dadf108e3ac06ce1c96d0105474f0b9667a2b89d91e3761f1d05a973',
), _BADGE_EDITS)
# Keep just the group flag through cold starts. Never cache the room ID or name.
_SNAPSHOT = 'store/sidebar-snapshot.ts'
_SNAPSHOT_VERSIONS = dict.fromkeys((
    '6ec7aae31edb9f1fad8f8cb886288cd9bc3e94e8a23809f95e8aac5650ced396',
    'd1ae3c2ac9cc7b52e25774ce33653251d8b4a054c81b0448e17b8dae0e16f36e',
), (
    ('  out.preview = null', """  out.preview = null
  if (row.source === 'wechat_native' && 'chat_type' in row && row.chat_type === 'group') {
    Object.assign(out, { chat_type: 'group' })
  }"""),
    ('    source: optionalString(row.source),', """    source: optionalString(row.source),
    ...(row.source === 'wechat_native' && row.chat_type === 'group' ? { chat_type: 'group' } : {}),"""),
))
VIEWS = {
    "app/messaging/portal-view.tsx": (
        "73ff21b502bece16ff396cc757d3d057ed2dc6b1c4841963936106952600e929",
        (
            ("import { CatalogSheet, MessagingPortalSkeleton, PlatformSheet } from './sheets'",
             "import { CatalogSheet, MessagingPortalSkeleton, PlatformSheet } from './sheets'\n"
             "import { useWechatNativeSetup } from './WechatNative'"),
            ("  const scopeKey = profileScopeKey(scopeProfile)",
             "  const scopeKey = profileScopeKey(scopeProfile)\n"
             "  const wechatSetup = useWechatNativeSetup(platforms, scopeProfile)"),
            ("            restartNotice={restartNotice}\n          />",
             "            restartNotice={restartNotice || wechatSetup ? <>{restartNotice}{wechatSetup}</> : null}\n          />"),
        ),
    ),
    "app/messaging/platform-icon.tsx": (
        "d59122f267465051019e37a697d993d08647b59b5a5ce9b5ff91a9a6b0fbb3ab",
        (
            (WEIXIN, WEIXIN + "\n" + WEIXIN.replace("weixin:", "wechat_native:")),
            (GLYPH, """<Icon
            aria-hidden="true"
            className="portal-session-source-svg"
            style={platformId === 'wechat_native' ? { color: spec.color } : undefined}
            title=""
          />"""),
        ),
    ),
    "lib/session-source.ts": (
        "3bd0a0d4e24b0aa05f54acd48abb27c18e609b14650c6137dbf863a2493dae99",
        (("  weixin: 'WeChat',", "  wechat_native: 'WeChat Native',\n  weixin: 'WeChat',"),),
    ),
    "app/routines/routine-fields.tsx": (
        "c9cab714b811f90fd274f9e95dc30607c02436f5dc9f3136b13742ea87963d9d",
        (
            ("import { useRoutinesCopy } from './routines-copy'",
             """import { useRoutinesCopy } from './routines-copy'
import WechatRoutine, { type WechatRoutineScope, useWechatRoutineTarget } from './WechatRoutine'
import { hasWechat, isWechatRoute } from './wechat-routes'"""),
            ("interface DeliveryFieldProps {", """interface DeliveryFieldProps {
  prompt: string
  wechatScope: WechatRoutineScope"""),
            ("DeliveryField({ onChange, profile, source, value }",
             "DeliveryField({ onChange, profile, prompt, source, value, wechatScope }"),
            ("  const selected = deliveryTargets(value)", """  const selected = deliveryTargets(value)
  const wechat = useWechatRoutineTarget(wechatScope)
  const wechatAvailable = wechatScope.eligible && wechat.isSuccess && wechat.data === true
  const showWechat = wechatAvailable || hasWechat(value)"""),
            ("  const offered = (targets.data ?? []).filter(target => {",
             """  const offered = (targets.data ?? []).filter(target => {
    if (isWechatRoute(target.id)) return false"""),
            ("    ...selected\n      .filter(id => !offered.some(target => target.id === id))",
             "    ...selected\n      .filter(id => !isWechatRoute(id) && !offered.some(target => target.id === id))"),
            ("        {!targets.isPending && !options.some(target => agentChatTarget(target.id) === null) && (",
             """        {showWechat && (
          <WechatRoutine available={wechatAvailable} connectionId={wechatScope.connectionId}
            key={wechatScope.key}
            onChange={onChange} prompt={prompt} value={value} />
        )}
        {!showWechat && !targets.isPending && !options.some(target => agentChatTarget(target.id) === null) && ("""),
        ),
    ),
    "app/routines/routine-detail.tsx": (
        "f1ba8acd0c33b869bea14f29fcff5389f931f9c7be1d4ec8dd7de892c6a5267b",
        (
            ("import type { RoutineActions } from './use-routine-actions'",
             """import type { RoutineActions } from './use-routine-actions'
import { isWechatRoute, wechatRecipient } from './wechat-routes'"""),
            ("        return t.cron.deliveryLabels[target] ?? target",
             """        if (isWechatRoute(target)) return 'WeChat Native · ' + wechatRecipient(target)
        return t.cron.deliveryLabels[target] ?? target"""),
        ),
    ),
}


# These are the two tested layouts. Keep the upstream sheet and native paused-draft logic intact.
_SHEET = "app/routines/routine-sheet.tsx"
_SHEET_104 = "39cc68ee3fd6cac9d9c718a13113b4d4445824112c2cd64d1a32f1501c2b368d"
_SHEET_108 = "de8423b59924c1dd6d0bf1671fc14f8e100a9f81b488ff4e3f17c57cd83a4948"
_SHEET_COMMON = (
    ("import { routineTitle } from './routine-model'", """import { routineTitle } from './routine-model'
import { type WechatRoutineScope, useWechatRoutineScope, wechatRoutineScope } from './WechatRoutine'
import { hasWechat, withoutWechat } from './wechat-routes'"""),
    ("  const [draft, setDraft] = useState(() => initialDraft(sheet, job, activeProfile))", """  const [draft, setDraft] = useState(() => initialDraft(sheet, job, activeProfile))
  const wechatScope = useWechatRoutineScope(job ? source.scopeFor(job) : source.createScope(draft.profile))
  const [draftWechatScope, setDraftWechatScope] = useState(wechatScope.key)
  if (draftWechatScope !== wechatScope.key) {
    setDraftWechatScope(wechatScope.key)
    if (hasWechat(draft.deliver)) setDraft({ ...draft, deliver: withoutWechat(draft.deliver) })
  }
  const checkWechatOwner = (scope: ReturnType<RoutineSource['createScope']>) => {
    if (hasWechat(draft.deliver) && wechatRoutineScope(scope).key !== draftWechatScope) {
      throw new Error('微信收件人所在连接已变更，请重新选择。')
    }
    return scope
  }"""),
    ("  const set = (patch: Partial<RoutineDraft>) => setDraft(current => ({ ...current, ...patch }))", """  const set = (patch: Partial<RoutineDraft>) => setDraft(current => {
    const next = { ...current, ...patch }
    if (next.profile !== current.profile) next.deliver = withoutWechat(next.deliver)
    else if (next.prompt !== current.prompt) next.deliver = withoutWechat(next.deliver, true)
    return next
  })"""),
    ("    if (next === 'blank') {\n      set({ skills: [] })\n    }", """    setDraft(current => ({
      ...current, ...(next === 'blank' ? { skills: [] } : {}), deliver: withoutWechat(current.deliver)
    }))"""),
    ("    setDraft(current => draftFromTemplate(picked, current))", """    setDraft(current => {
      const next = draftFromTemplate(picked, current)
      return { ...next, deliver: withoutWechat(next.deliver) }
    })"""),
    ("onClick={() => setTemplate(null)}", """onClick={() => {
                setTemplate(null)
                setDraft(current => ({ ...current, deliver: withoutWechat(current.deliver) }))
              }}"""),
    ("              source={source}\n            />", "              source={source}\n              wechatScope={wechatScope}\n            />"),
    ("interface FieldsProps {", "interface FieldsProps {\n  wechatScope: WechatRoutineScope"),
    ("function RoutineFields({ developer, draft, error, job, set, source }",
     "function RoutineFields({ developer, draft, error, job, set, source, wechatScope }"),
    ("<DeliveryField onChange={deliver => set({ deliver })} profile={draft.profile} source={source} value={draft.deliver} />",
     """<DeliveryField onChange={deliver => set({ deliver })} profile={draft.profile} prompt={draft.prompt}
        source={source} value={draft.deliver} wechatScope={wechatScope} />"""),
)
_SHEET_VERSIONS = {
    _SHEET_104: _SHEET_COMMON + (
        ("await save(job, draft, source)", "await save(job, draft, source, checkWechatOwner)"),
        ("function save(job: CronJob | null, draft: RoutineDraft, source: RoutineSource): Promise<CronJob | null> {",
         """function save(job: CronJob | null, draft: RoutineDraft, source: RoutineSource,
  checkWechatOwner: (scope: ReturnType<RoutineSource['createScope']>) => ReturnType<RoutineSource['createScope']>
): Promise<CronJob | null> {"""),
        ("updateCronJob(job.id, updatePayload(draft, job), source.scopeFor(job))",
         "updateCronJob(job.id, updatePayload(draft, job), checkWechatOwner(source.scopeFor(job)))"),
        ("createCronJob(createPayload(draft), source.createScope(draft.profile))",
         "createCronJob(createPayload(draft), checkWechatOwner(source.createScope(draft.profile)))"),
    ),
    _SHEET_108: _SHEET_COMMON + (
        ("updateCronJob(job.id, updatePayload(draft, job), source.scopeFor(job))",
         "updateCronJob(job.id, updatePayload(draft, job), checkWechatOwner(source.scopeFor(job)))"),
        ("return createCronJob(body, scope)", "return createCronJob(body, checkWechatOwner(scope))"),
        ("await createPausedCronJob(attempt.id, body, scope, resolved)",
         "await createPausedCronJob(attempt.id, body, checkWechatOwner(scope), resolved)"),
    ),
}

def update_view(name: str, original: bytes) -> bytes:
    versions = {_SHEET: _SHEET_VERSIONS, _SIDEBAR: _SIDEBAR_VERSIONS, _SNAPSHOT: _SNAPSHOT_VERSIONS}.get(name)
    if versions is None:
        versions = {VIEWS[name][0]: VIEWS[name][1]}
    text = original.decode("utf-8")
    for digest, edits in versions.items():
        clean = text
        for before, after in edits:
            clean = clean.replace(after, before, 1)
        if hashlib.sha256(clean.encode()).hexdigest() != digest:
            continue
        modified = clean
        for before, after in edits:
            if modified.count(before) != 1:
                raise SystemExit(f"Missing or ambiguous platform marker in {name}")
            modified = modified.replace(before, after, 1)
        if text not in (modified, clean):
            raise SystemExit(f"Partial installation in {name}")
        return modified.encode()
    raise SystemExit(f"Unsupported Hermes source in {name}. Check the view before installing.")


def patch(name: str, original: bytes) -> bytes:
    text = original.decode("utf-8")
    imported = INDEX_IMPORT if name == "index.tsx" else IMPORT
    clean = text.replace(imported + "\n", "", 1)
    if name == "index.tsx":
        clean = clean.replace(CLASSIC_SETUP, "", 1)
    lines = clean.splitlines(keepends=True)
    clean = "".join(line for line in lines if line.strip() != PANEL)
    clean = clean.replace(NATIVE_GUARD, "")
    for before, after in MANAGED_TOGGLES[name]:
        clean = clean.replace(after, before, 1)
    if hashlib.sha256(clean.encode()).hexdigest() != EXPECTED[name]:
        raise SystemExit(f"Unsupported Hermes source in {name}. Check the messaging views before installing.")
    if clean.count(MARKER) != 1 or clean.count("import './messaging.css'") != 1:
        raise SystemExit(f"Missing or ambiguous mount point in {name}")
    indent = clean[:clean.index(MARKER)].split("\n")[-1]
    modified = clean.replace("import './messaging.css'", "import './messaging.css'\n" + imported)
    if name == "sheets.tsx":
        # Leave the fixed sheet heading small. Even 500 grants must scroll.
        modified = modified.replace('            {!viaRelay ? (\n              <SheetSetupSections',
                                     '            ' + PANEL + '\n            {' + NATIVE_GUARD +
                                     '!viaRelay ? (\n              <SheetSetupSections')
        modified = modified.replace('{!viaRelay && !telegramReady ?', '{' + NATIVE_GUARD + '!viaRelay && !telegramReady ?')
    else:
        anchor = '          <div className="min-h-0 flex-1">\n            <MasterDetail>'
        if modified.count(anchor) != 1:
            raise SystemExit("Missing or ambiguous classic messaging list")
        modified = modified.replace(anchor, CLASSIC_SETUP + anchor, 1)
        modified = modified.replace(MARKER, MARKER + "\n" + indent + PANEL)
        modified = modified.replace('{!platform.relay_exclusive && (\n        <DirectSetupSections',
                                   '{' + NATIVE_GUARD + '!platform.relay_exclusive && (\n        <DirectSetupSections')
    if modified.count(PANEL) != 1 or NATIVE_GUARD not in modified:
        raise SystemExit("Unrecognized setup section")
    for before, after in MANAGED_TOGGLES[name]:
        if modified.count(before) != 1:
            raise SystemExit(f"Missing or ambiguous platform switch in {name}")
        modified = modified.replace(before, after, 1)
    if text not in (modified, clean):
        raise SystemExit(f"Partial or ambiguous previous installation in {name}")
    return modified.encode()


def install(desktop: Path) -> None:
    root = desktop.resolve(strict=True) / "src"
    views = root / "app/messaging"
    assets = {views / name: name for name in MESSAGING_FILES}
    assets.update({root / 'app/routines' / name: name for name in ROUTINE_FILES})
    patches = (*VIEWS, _SHEET, _SIDEBAR, _SNAPSHOT)
    targets = [views / name for name in EXPECTED] + [root / name for name in patches] + list(assets)
    if any(dest.is_symlink() or dest.parent.resolve(strict=True) != dest.parent for dest in targets):
        raise SystemExit("Refusing to write through symlinks")
    # Validate the entire patch set before writing any file.
    changes = {views / name: patch(name, (views / name).read_bytes()) for name in EXPECTED}
    changes.update({root / name: update_view(name, (root / name).read_bytes()) for name in patches})
    for dest, name in assets.items():
        source = Path(__file__).with_name(name).read_bytes()
        if dest.exists() and dest.read_bytes() != source:
            raise SystemExit(f"Conflicting {name}. Start from a fresh image source tree.")
        changes[dest] = source
    for dest, data in changes.items():
        if dest.exists() and dest.read_bytes() == data:
            continue
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as handle:
            handle.write(data)
            os.fchmod(handle.fileno(), 0o644)
        os.replace(handle.name, dest)
    print("WeChat Native management, platform badges and routine delivery ready.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: apply.py <apps/desktop>")
    install(Path(sys.argv[1]))
