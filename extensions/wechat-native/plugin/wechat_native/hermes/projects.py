"""Initial sidebar membership for new WeChat gateway conversations."""
import hashlib
from pathlib import Path
import re
from threading import Lock
import unicodedata


PROJECT_NAME = "WeChat-Native"
_project_lock = Lock()


def ensure_group_project(home: Path, room: str, display: str = "") -> str:
    """Keep the project stable across group renames and duplicate display names."""
    if not isinstance(room, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}@chatroom", room):
        raise ValueError("Invalid group identifier")
    # Use only a display label and an opaque reference in the sidebar. A
    # room's title is untrusted data, never a profile name or a folder.
    title = "".join(c for c in display if not unicodedata.category(c).startswith("C"))
    title = " ".join(title.split())[:48] or "微信群"
    suffix = " · " + hashlib.sha256(room.encode()).hexdigest()[:12]
    return _project_id(home, group_suffix=suffix, display=title)


def _project_id(home: Path, *, group_suffix="", display="") -> str:
    from ..compat.native import projects_db

    # A gateway owns its profiles exclusively. Serialize concurrent first
    # turns across routes without nesting the native create transaction.
    root, scope = home, {}
    if hasattr(projects_db, "shared_projects_root"):
        root, profile = projects_db.shared_projects_root(home)
        scope = {"profile": profile}
    with _project_lock, projects_db.connect_closing(root / "projects.db", **scope) as conn:
        for project in projects_db.list_projects(conn, **scope):
            if group_suffix:
                if (project.name.startswith("微信 · ") and project.name.endswith(group_suffix)
                        and (not scope or project.agents == [scope["profile"]])
                        and not project.folders and not project.primary_path):
                    return project.id
            elif project.name == PROJECT_NAME:
                return project.id
        name = "微信 · " + display + group_suffix if group_suffix else PROJECT_NAME
        return projects_db.create_project(conn, name=name, **scope)


def file_new_session(store, session_id: str) -> None:
    """Apply the default once, through the same revision fence as a sidebar move."""
    from ..compat.native import parse_mutation

    row = store.sessions.get(session_id)
    if (row is None or row.source != "wechat_native" or row.chat_type not in ("dm", "group")
            or row.project_id is not None or row.runtime_revision != 0):
        return
    epoch = store.runtime.current_epoch()
    if epoch is None:
        return
    home = Path(store.scope.profile_dir)
    # Owner and friend conversations in ordinary rooms stay in their original
    # project. The namespace below is set only on a room-bound grant.
    if row.chat_type == "group" and re.fullmatch(r"room-[a-f0-9]{24}", getattr(row, "thread_id", "") or ""):
        project_id = ensure_group_project(home, row.chat_id)
    else:
        project_id = _project_id(home)
    command = parse_mutation("sidebar", {
        "project_membership": {"state": "assigned", "project_id": project_id},
    })
    store.runtime.mutate(
        epoch, principal_id="wechat_native", session_id=session_id,
        request_id="initial-project", expected_revision=0, command=command, owner=None,
    )
