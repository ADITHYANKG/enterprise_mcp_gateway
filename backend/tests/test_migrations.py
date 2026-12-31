"""The Alembic migrations build the same schema the models describe."""

import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, inspect

import app.models  # noqa: F401
from app.database.base import Base

BACKEND = Path(__file__).parent.parent


def alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    # A subprocess: Alembic's env.py starts its own event loop.
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-x", f"db_url={url}", *args],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_migrations_apply_match_models_and_reverse(tmp_path: Path) -> None:
    path = (tmp_path / "migrated.db").as_posix()
    url = f"sqlite+aiosqlite:///{path}"

    upgraded = alembic(url, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr

    engine = create_engine(f"sqlite:///{path}")
    tables = set(inspect(engine).get_table_names())
    assert set(Base.metadata.tables) | {"alembic_version"} == tables
    for required in (
        "users", "roles", "permissions", "mcp_servers", "mcp_tools",
        "user_server_permissions", "user_tool_permissions", "tool_executions",
        "approval_requests", "audit_logs", "workflow_states",
    ):  # fmt: skip
        assert required in tables
    engine.dispose()

    # No drift between the migration history and the models.
    check = alembic(url, "check")
    assert check.returncode == 0, check.stdout + check.stderr

    downgraded = alembic(url, "downgrade", "base")
    assert downgraded.returncode == 0, downgraded.stderr
    engine = create_engine(f"sqlite:///{path}")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    engine.dispose()

    assert alembic(url, "upgrade", "head").returncode == 0
