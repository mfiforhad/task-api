from typing import Final

MEMBER: Final = "member"
ADMIN: Final = "admin"

ROLE_PERMISSIONS: Final[dict[str, set[str]]] = {
    MEMBER: {
        "profile:read",
        "tasks:read:own",
        "tasks:write:own",
    },
    ADMIN: {
        "*",
    },
}


def has_permission(role: str, permission: str) -> bool:
    permissions = ROLE_PERMISSIONS.get(role, set())
    return "*" in permissions or permission in permissions


def is_admin(role: str) -> bool:
    return role == ADMIN
