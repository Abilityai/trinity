"""How an account is written where a person is recorded by email
(abilityai/trinity-enterprise#1670).

A username is not an email: it is free text and can read as somebody else's
address, and an account may have no email at all (the built-in admin). A pure
leaf, so a writer in any layer can use it.
"""
from typing import Any, Mapping, Optional


def _field(user: Any, name: str) -> Any:
    return user.get(name) if isinstance(user, Mapping) else getattr(user, name, None)


def recorded_email(user: Any) -> Optional[str]:
    """What `source_user_email` holds for this account: its email; else its
    username, when that cannot be read as an address; else `account:<id>`,
    which matches nobody's email. None when the account names nothing."""
    email = _field(user, "email")
    if email:
        return email
    username = _field(user, "username") or None
    if isinstance(username, str) and "@" in username:
        return f"account:{_field(user, 'id')}"
    return username
