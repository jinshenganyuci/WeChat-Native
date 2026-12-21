"""Initial sidebar membership for new WeChat gateway conversations."""
from pathlib import Path
from threading import Lock


PROJECT_NAME = "WeChat-Native"
_project_lock = Lock()


def _project_id(home: Path) -> str:
    from hermes_cli import projects_db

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


def file_new_session(store, session_id: str) -> None:
    """Apply the default once, through the same revision fence as a sidebar move."""
    from persistence.authority.runtime import parse_mutation

    row = store.sessions.get(session_id)
    if (row is None or row.source != "wechat_native" or row.chat_type not in ("dm", "group")
            or row.project_id is not None or row.runtime_revision != 0):
        return
    epoch = store.runtime.current_epoch()
    if epoch is None:
        return
    project_id = _project_id(Path(store.scope.profile_dir))
    command = parse_mutation("sidebar", {
        "project_membership": {"state": "assigned", "project_id": project_id},
    })
    store.runtime.mutate(
        epoch, principal_id="wechat_native", session_id=session_id,
        request_id="initial-project", expected_revision=0, command=command, owner=None,
    )
