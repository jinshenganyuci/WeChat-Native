"""Initial sidebar membership for new WeChat gateway conversations."""
import hashlib
from pathlib import Path
import sqlite3
from contextlib import closing
from threading import Lock


PROJECT_NAME = "WeChat-Native"
_project_lock = Lock()


def _project_id(home: Path) -> str:
    from ..compat.native import projects_db

    # A gateway owns its profiles exclusively. Serialize concurrent first
    # turns across routes without nesting the native create transaction.
    root, scope = home, {}
    if hasattr(projects_db, "shared_projects_root"):
        root, profile = projects_db.shared_projects_root(home)
        scope = {"profile": profile}
    with _project_lock, projects_db.connect_closing(root / "projects.db", **scope) as conn:
        for project in projects_db.list_projects(conn, **scope):
            if project.name == PROJECT_NAME:
                return project.id
        return projects_db.create_project(conn, name=PROJECT_NAME, **scope)


def flatten_legacy(store, room=None):
    """Retire only a private generated project containing WeChat sessions alone."""
    from ..compat.native import projects_db, parse_mutation

    home = Path(store.scope.profile_dir)
    root, profile = projects_db.shared_projects_root(home)
    db = home / "state.db"
    if (profile == "default" or not (root / "projects.db").exists() or not db.is_file() or db.is_symlink()):
        return
    suffix = " · " + hashlib.sha256(room.encode()).hexdigest()[:12] if room else None
    with _project_lock, projects_db.connect_closing(root / "projects.db", profile=profile) as conn:
        for project in projects_db.list_projects(conn, profile=profile):
            matches = (project.name.startswith("微信 · ") and project.name.endswith(suffix)
                       if suffix else project.name == PROJECT_NAME)
            if (not matches or project.agents != [profile] or project.folders or project.primary_path
                    or projects_db.get_active_id(conn, profile=profile) == project.id):
                continue
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as read:
                rows = read.execute("SELECT id,source FROM sessions WHERE project_id=?", (project.id,)).fetchall()
                if (not room and not rows) or any(src != "wechat_native" for _, src in rows):
                    continue
                for sid, _ in rows:
                    row = store.sessions.get(sid)
                    if row is None or row.project_id != project.id or row.source != "wechat_native":
                        break
                    store.runtime.mutate(
                        store.runtime.current_epoch(), principal_id="wechat_native", session_id=sid,
                        request_id="flatten-" + project.id, expected_revision=row.runtime_revision,
                        command=parse_mutation("sidebar", {"project_membership": {"state": "auto"}}), owner=None,
                    )
                if not read.execute("SELECT 1 FROM sessions WHERE project_id=?", (project.id,)).fetchone():
                    projects_db.archive_project(conn, project.id, profile=profile)


def file_new_session(store, session_id: str) -> None:
    """Only the main profile needs a project to separate WeChat from WebUI."""
    from ..compat.native import parse_mutation, get_default_hermes_root

    row = store.sessions.get(session_id)
    if (row is None or row.source != "wechat_native" or row.chat_type not in ("dm", "group")
            or row.project_id is not None or row.runtime_revision != 0):
        return
    home = Path(store.scope.profile_dir)
    if home != get_default_hermes_root():
        return
    epoch = store.runtime.current_epoch()
    if epoch is None:
        return
    project_id = _project_id(home)
    command = parse_mutation("sidebar", {
        "project_membership": {"state": "assigned", "project_id": project_id},
    })
    store.runtime.mutate(
        epoch, principal_id="wechat_native", session_id=session_id,
        request_id="initial-project", expected_revision=0, command=command, owner=None,
    )
