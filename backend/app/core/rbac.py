"""Role and permission definitions.

Code is the source of truth: ``sync_rbac`` (run at start-up) makes the database
match these definitions, so adding a permission never needs a data migration.
"""

from enum import StrEnum


class Permission(StrEnum):
    SERVERS_READ = "servers:read"
    SERVERS_MANAGE = "servers:manage"  # register / update / remove any server
    SERVERS_OPERATE = "servers:operate"  # connect / refresh servers the user manages
    TOOLS_READ = "tools:read"
    TOOLS_EXECUTE = "tools:execute"
    TOOLS_MANAGE = "tools:manage"  # enable / disable, approval policy
    EXECUTIONS_READ = "executions:read"  # own executions
    EXECUTIONS_READ_ALL = "executions:read_all"
    APPROVALS_READ = "approvals:read"
    APPROVALS_DECIDE = "approvals:decide"
    USERS_READ = "users:read"
    USERS_MANAGE = "users:manage"
    AUDIT_READ = "audit:read"
    METRICS_READ = "metrics:read"
    AGENT_RUN = "agent:run"


class RoleName(StrEnum):
    ADMIN = "admin"
    DEVELOPER = "developer"
    VIEWER = "viewer"


ROLE_DESCRIPTIONS: dict[RoleName, str] = {
    RoleName.ADMIN: "Full access to every server, tool and administrative function.",
    RoleName.DEVELOPER: "Executes granted tools and operates servers they have been given.",
    RoleName.VIEWER: "Read-only access.",
}

ROLE_PERMISSIONS: dict[RoleName, frozenset[Permission]] = {
    RoleName.ADMIN: frozenset(Permission),
    RoleName.DEVELOPER: frozenset(
        {
            Permission.SERVERS_READ,
            Permission.SERVERS_OPERATE,
            Permission.TOOLS_READ,
            Permission.TOOLS_EXECUTE,
            Permission.EXECUTIONS_READ,
            Permission.APPROVALS_READ,
            Permission.METRICS_READ,
            Permission.AGENT_RUN,
        }
    ),
    RoleName.VIEWER: frozenset(
        {
            Permission.SERVERS_READ,
            Permission.TOOLS_READ,
            Permission.EXECUTIONS_READ,
            Permission.METRICS_READ,
        }
    ),
}
