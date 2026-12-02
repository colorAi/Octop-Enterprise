"""Enterprise guard helpers for public SkillHub / ClawHub access."""

from __future__ import annotations

from typing import Any

from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User


def public_skillhub_available(server: Any, user: User) -> bool:
    """The deployment opts in to the public registry for administrators."""
    cfg = getattr(server, "config", None) or getattr(
        getattr(server, "services", None), "config", None
    )
    return user.is_admin and bool(getattr(cfg, "enable_public_skillhub", False))


def require_public_skillhub(server: Any, user: User) -> None:
    if not public_skillhub_available(server, user):
        raise OctopError(
            ErrorCode.FORBIDDEN, "public SkillHub requires an enabled registry and an administrator"
        )


def require_public_skillhub_for_url(server: Any, user: User, url: str) -> None:
    """Apply the same access policy to ClawHub URL imports."""
    from octop.infra.skills.skills_hub import is_clawhub_skill_url

    if is_clawhub_skill_url(url):
        require_public_skillhub(server, user)
