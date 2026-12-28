"""
User management database operations.

Handles user CRUD, authentication, and profile management.

Pilot module for the configurable database backend (#300 Phase 2): converted
from raw sqlite3 to SQLAlchemy Core so it runs unchanged on both SQLite and
PostgreSQL. Queries are built from the ``users`` table in ``db/tables.py``
(dialect-agnostic expressions, no ``?``/``%s`` placeholders), and the engine is
resolved from ``DATABASE_URL`` via ``db/engine.py``. The public API of
``UserOperations`` is unchanged — callers (and the ``DatabaseManager`` facade)
are unaffected.
"""

import logging
import secrets
from dataclasses import dataclass
from typing import Optional, Dict, List, Any

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from .engine import get_engine
from .tables import agent_ownership, agent_sharing, users
from db_models import UserCreate
from utils import request_memo
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)

# trinity-enterprise#720 — `users.email` is unique on its lower-cased value.
# The index is created by both migration tracks and by `db/schema.py`.
EMAIL_UNIQUE_INDEX = "idx_users_email_unique"


@dataclass(frozen=True)
class PeopleScope:
    """Who may appear in a people search (trinity-enterprise#1153): a picker's
    `kind` (also its rate-limit budget) and the conditions over `users` that
    bound it. Built by a `people_scope_*` method, never by a caller's own SQL."""
    kind: str
    conds: tuple = ()
    empty: bool = False


class EmailInUseError(Exception):
    """Another account already holds this sign-in email (ent#720).

    Every sign-in path resolves the account by email ALONE, so two rows with
    one address make "who is this person" a coin toss — and the second writer
    inherits whatever is shared with the address. Raised by the one checked
    write below, never by a caller's own pre-check."""

    def __init__(self, email: str):
        super().__init__("That email is already associated with another account")
        self.email = email


def normalize_email(email: Optional[str]) -> Optional[str]:
    """The stored form of a sign-in email: trimmed, lower-cased, or None."""
    email = (email or "").strip().lower()
    return email or None


def _is_email_conflict(exc: IntegrityError) -> bool:
    """A lost race on the unique email index (not some other constraint)."""
    text = str(getattr(exc, "orig", exc)).lower()
    return EMAIL_UNIQUE_INDEX in text or "users.email" in text or "lower(email)" in text


class UserOperations:
    """User database operations."""

    # Columns returned for a full user record (includes password_hash).
    _USER_COLUMNS = (
        users.c.id,
        users.c.username,
        users.c.password_hash,
        users.c.role,
        users.c.auth0_sub,
        users.c.name,
        users.c.picture,
        users.c.email,
        users.c.created_at,
        users.c.updated_at,
        users.c.last_login,
        users.c.suspended_at,
    )

    @staticmethod
    def _row_to_user_dict(row) -> Dict:
        """Convert a user row (RowMapping) to a dictionary."""
        return {
            "id": row["id"],
            "username": row["username"],
            "password": row["password_hash"],  # Keep as "password" for backward compat
            "role": row["role"],
            "auth0_sub": row["auth0_sub"],
            "name": row["name"],
            "picture": row["picture"],
            "email": row["email"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_login": row["last_login"],
            "suspended_at": row["suspended_at"],  # #995 — NULL = active
        }

    def _get_user_by_field(self, field: str, value: Any) -> Optional[Dict]:
        """Generic user lookup by any column."""
        column = users.c[field]
        stmt = select(*self._USER_COLUMNS).where(column == value)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return self._row_to_user_dict(row) if row else None

    @request_memo.memoized_method
    def get_user_by_username(self, username: str) -> Optional[Dict]:
        """Get user by username."""
        return self._get_user_by_field("username", username)

    def get_user_by_auth0_sub(self, auth0_sub: str) -> Optional[Dict]:
        """Get user by Auth0 subject ID."""
        return self._get_user_by_field("auth0_sub", auth0_sub)

    def get_user_by_id(self, user_id: int) -> Optional[Dict]:
        """Get user by ID."""
        return self._get_user_by_field("id", user_id)

    def get_users_by_ids(self, user_ids: List[int]) -> Dict[int, Dict]:
        """`{id: user}` for many ids in ONE query (#4281: a fleet read rates
        every schedule's creator without a lookup per creator). Ids with no
        user row are absent."""
        ids = list(dict.fromkeys(i for i in user_ids if isinstance(i, int)))
        if not ids:
            return {}
        stmt = select(*self._USER_COLUMNS).where(users.c.id.in_(ids))
        with get_engine().connect() as conn:
            return {row["id"]: self._row_to_user_dict(row) for row in conn.execute(stmt).mappings()}

    @request_memo.memoized_method
    def get_user_by_email(self, email: str) -> Optional[Dict]:
        """Get user by email address — case-insensitively, the way it is unique
        (ent#720)."""
        email = normalize_email(email)
        if not email:
            return None
        stmt = select(*self._USER_COLUMNS).where(func.lower(users.c.email) == email)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return self._row_to_user_dict(row) if row else None

    def get_users_by_emails(self, emails) -> Dict[str, Optional[Dict]]:
        """`{email as given: user or None}` in ONE query (#4671) — the batch
        form of `get_user_by_email`, matched the same way. Inside a
        `request_memo.scope()` it also answers the per-email read for the rest
        of the scope, so a list resolves its people once instead of per row."""
        asked = {e: normalize_email(e) for e in dict.fromkeys(emails or []) if isinstance(e, str)}
        wanted = sorted({n for n in asked.values() if n})
        found: Dict[str, Dict] = {}
        if wanted:
            stmt = select(*self._USER_COLUMNS).where(func.lower(users.c.email).in_(wanted))
            with get_engine().connect() as conn:
                for row in conn.execute(stmt).mappings():
                    user = self._row_to_user_dict(row)
                    found.setdefault(normalize_email(user.get("email")), user)
        out = {given: found.get(normalized) for given, normalized in asked.items()}
        for given, user in out.items():
            self.get_user_by_email.prime(given, value=user)
        return out

    # ---------------------------------------------------------------- ent#720
    # THE writer of `users.email`. Every path that sets the column — insert or
    # update — goes through `_insert_user` / `_update_user_row`, which normalise
    # the address, refuse one another account holds, and turn a lost race on the
    # unique index into the same refusal. `test_ent720_email_binding.py`
    # enumerates the writers so a new one cannot bypass this.

    @staticmethod
    def _assert_email_free(conn, email: Optional[str], username: str) -> None:
        if not email:
            return
        taken = conn.execute(
            select(users.c.username).where(
                func.lower(users.c.email) == email, users.c.username != username)
        ).first()
        if taken:
            raise EmailInUseError(email)

    def _insert_user(self, conn, values: Dict):
        """Insert one users row through the email check. Returns the result."""
        values = dict(values)
        if "email" in values:
            values["email"] = normalize_email(values["email"])
            self._assert_email_free(conn, values["email"], values["username"])
        try:
            with conn.begin_nested():
                return conn.execute(insert(users).values(**values))
        except IntegrityError as exc:
            if _is_email_conflict(exc):
                raise EmailInUseError(values.get("email") or "") from exc
            raise

    def _update_user_row(self, conn, username: str, values: Dict):
        """Update one users row through the email check. Returns the result."""
        values = dict(values)
        if "email" in values:
            values["email"] = normalize_email(values["email"])
            self._assert_email_free(conn, values["email"], username)
        try:
            with conn.begin_nested():
                return conn.execute(update(users).where(users.c.username == username).values(**values))
        except IntegrityError as exc:
            if _is_email_conflict(exc):
                raise EmailInUseError(values.get("email") or "") from exc
            raise

    def is_email_account_suspended(self, email: str) -> bool:
        """True when the account holding this sign-in email is suspended
        (ent#720) — the account-state rule the channel redeemers share with
        `get_current_user`. No account → False (nothing to suspend)."""
        user = self.get_user_by_email(email)
        return bool(user and user.get("suspended_at"))

    def create_user(self, user_data: UserCreate) -> Dict:
        """Create a new user."""
        now = utc_now_iso()
        email = user_data.email or user_data.username  # Use username as email if not provided

        email = normalize_email(email)
        with get_engine().begin() as conn:
            result = self._insert_user(conn, dict(
                username=user_data.username,
                password_hash=user_data.password,
                role=user_data.role,
                auth0_sub=user_data.auth0_sub,
                name=user_data.name,
                picture=user_data.picture,
                email=email,
                created_at=now,
                updated_at=now,
            ))
            user_id = result.inserted_primary_key[0]

        return {
            "id": user_id,
            "username": user_data.username,
            "password": user_data.password,
            "role": user_data.role,
            "auth0_sub": user_data.auth0_sub,
            "name": user_data.name,
            "picture": user_data.picture,
            "email": email,
            "created_at": now,
            "updated_at": now,
            "last_login": None,
        }

    def update_user(self, username: str, updates: Dict) -> Optional[Dict]:
        """Update user fields."""
        values = {
            key: value
            for key, value in updates.items()
            if key in ("name", "picture", "role", "email")
        }
        if not values:
            return self.get_user_by_username(username)

        values["updated_at"] = utc_now_iso()
        with get_engine().begin() as conn:
            self._update_user_row(conn, username, values)

        return self.get_user_by_username(username)

    def update_user_password(
        self, username: str, hashed_password: str, email: Optional[str] = None
    ) -> bool:
        """Update user's password hash, creating the user if it doesn't exist.

        For the admin user during first-time setup, this will create the user
        if it doesn't exist yet.

        Args:
            username: The username to update
            hashed_password: The bcrypt-hashed password
            email: When given, bound as the sign-in email in the same
                transaction, so the two are written together or not at all

        Returns:
            True if the user was updated or created successfully
        """
        now = utc_now_iso()
        with get_engine().begin() as conn:
            # Try to update existing user
            if email is not None:
                result = self._update_user_row(conn, username, dict(
                    password_hash=hashed_password, updated_at=now, email=email,
                ))
            else:
                result = conn.execute(
                    update(users)
                    .where(users.c.username == username)
                    .values(password_hash=hashed_password, updated_at=now)
                )
            if result.rowcount > 0:
                return True

            # User doesn't exist - create it (for admin user during first-time setup)
            result = self._insert_user(conn, dict(
                username=username,
                password_hash=hashed_password,
                role="admin",
                # No email: the admin is provisioned from ADMIN_PASSWORD, and
                # the first-run "Sign-in email" step is pending while it has
                # none. `email=username` made it read "admin" (#3554); the
                # SQLite seed already leaves it NULL.
                created_at=now,
                updated_at=now,
                **({"email": email} if email is not None else {}),
            ))
            return result.rowcount > 0

    def insert_email_user(self, email: str, role: str) -> Dict:
        """Create the account an email sign-in resolves to (ent#720).

        `username = email` as before — unless that username is already taken by
        an account that has since re-bound away from this address, in which
        case the new account gets a unique suffixed username. The insert used
        to hit `username UNIQUE` and surface as an unhandled 500.

        Two first sign-ins at once write the same username AND the same email,
        and which unique rule the database names first is its own affair. So any
        uniqueness fault is read by asking who holds the address now: somebody
        does, and it is the lost race `EmailInUseError` stands for."""
        email = normalize_email(email)
        now = utc_now_iso()
        username = email
        try:
            with get_engine().begin() as conn:
                if conn.execute(select(users.c.id).where(users.c.username == username)).first():
                    username = f"{email}~{secrets.token_hex(3)}"
                    logger.info("[ent#720] email sign-in username taken; created a suffixed username")
                self._insert_user(conn, dict(
                    username=username, email=email, role=role, created_at=now, updated_at=now,
                ))
        except IntegrityError as exc:
            with get_engine().connect() as conn:
                held = conn.execute(select(users.c.id).where(func.lower(users.c.email) == email)).first()
            if held:
                raise EmailInUseError(email) from exc
            raise
        return self.get_user_by_email(email)

    def update_last_login(self, username: str):
        """Update user's last login timestamp."""
        now = utc_now_iso()
        stmt = (
            update(users)
            .where(users.c.username == username)
            .values(last_login=now, updated_at=now)
        )
        with get_engine().begin() as conn:
            conn.execute(stmt)

    def get_or_create_auth0_user(self, auth0_sub: str, email: str, name: str = None, picture: str = None) -> Dict:
        """Get or create a user from Auth0 authentication."""
        # First try to find by auth0_sub
        user = self.get_user_by_auth0_sub(auth0_sub)
        if user:
            # Update profile info if changed
            updates = {}
            if name and name != user.get("name"):
                updates["name"] = name
            if picture and picture != user.get("picture"):
                updates["picture"] = picture
            if updates:
                self.update_user(user["username"], updates)
                user = self.get_user_by_username(user["username"])
            return user

        # The HOLDER of the address first (ent#720): an account whose username
        # is not its address (a re-bound one, a suffixed one) still owns this
        # sign-in identity, and a second row for it is refused by the unique
        # index. The legacy `username == email` match is only a fallback for a
        # row with NO email — an account that re-bound AWAY from this address
        # must not be handed it back through its old username.
        user = self.get_user_by_email(email)
        if not user:
            legacy = self.get_user_by_username(email)
            if legacy and not legacy.get("email"):
                user = legacy
        if user:
            email = user["username"]
            # Link auth0_sub to existing user
            stmt = (
                update(users)
                .where(users.c.username == email)
                .values(
                    auth0_sub=auth0_sub,
                    name=name,
                    picture=picture,
                    updated_at=utc_now_iso(),
                )
            )
            with get_engine().begin() as conn:
                conn.execute(stmt)
            return self.get_user_by_username(email)

        # Create new user
        user_data = UserCreate(
            username=email,
            password=None,  # Auth0 users don't have local passwords
            role="user",
            auth0_sub=auth0_sub,
            name=name,
            picture=picture,
            email=email
        )
        return self.create_user(user_data)

    def list_users(self) -> List[Dict]:
        """List all users (admin only)."""
        stmt = select(
            users.c.id,
            users.c.username,
            users.c.role,
            users.c.auth0_sub,
            users.c.name,
            users.c.picture,
            users.c.email,
            users.c.created_at,
            users.c.updated_at,
            users.c.last_login,
            users.c.suspended_at,
        ).order_by(users.c.created_at.desc())
        with get_engine().connect() as conn:
            return [dict(row) for row in conn.execute(stmt).mappings()]

    # ------------------------------------------------------- trinity-enterprise#631
    # Who a person may TAG in a conversation: a platform account that exists, is
    # not suspended, can be reached in the Workspace (it has an email — the
    # Inbox's address), and can already reach one of the conversation's agents
    # (owner, shared, or an admin). The population is scoped to the agents so
    # the picker is never a fleet-wide account dump (the ent#450 pattern), and
    # the SAME predicate answers "may this address be tagged" so a refusal can
    # never disagree with what the picker offered.

    @staticmethod
    def _reach_cond(agent_names: List[str]):
        """Can already reach one of these agents: an admin, an owner or a sharee."""
        agents = sorted({a for a in (agent_names or []) if a})
        owners = select(agent_ownership.c.owner_id).where(agent_ownership.c.agent_name.in_(agents))
        sharees = select(func.lower(agent_sharing.c.shared_with_email)).where(
            agent_sharing.c.agent_name.in_(agents))
        return or_(
            users.c.role == "admin",
            users.c.id.in_(owners),
            func.lower(users.c.email).in_(sharees),
        )

    @staticmethod
    def _taggable_conds(agent_names: List[str]) -> list:
        return [
            users.c.email.isnot(None),
            users.c.email != "",
            users.c.suspended_at.is_(None),
            UserOperations._reach_cond(agent_names),
        ]

    _TAGGABLE_COLUMNS = (users.c.username, users.c.name, users.c.email)

    # ------------------------------------------------------- trinity-enterprise#1153
    # One people search behind every picker. A caller says only WHO MAY APPEAR, as
    # a scope built here (the SQL stays in this layer); `search_people` applies the
    # rest — the match, the suspended/no-email/asker exclusions, the order and the
    # cap — so no picker can drift into a list of every account. Only
    # `services/people_search_service.search` calls it (a static guard pins that).

    @staticmethod
    def people_scope_agent_reach(agent_names: List[str]) -> "PeopleScope":
        """People who can already reach one of these agents: owner, sharee or an
        admin (who may be tagged in a conversation with them, ent#631)."""
        if not any(agent_names or []):
            return PeopleScope("agent_reach", empty=True)
        return PeopleScope("agent_reach", (UserOperations._reach_cond(agent_names),))

    @staticmethod
    def people_scope_share_candidates(agent_name: str) -> "PeopleScope":
        """People this agent could be shared with (ent#450): not its owner and not
        already on its roster."""
        owners = select(agent_ownership.c.owner_id).where(
            agent_ownership.c.agent_name == agent_name, agent_ownership.c.owner_id.isnot(None))
        sharees = select(func.lower(agent_sharing.c.shared_with_email)).where(
            agent_sharing.c.agent_name == agent_name)
        return PeopleScope("share_candidates", (
            users.c.id.notin_(owners),
            func.lower(users.c.email).notin_(sharees),
        ))

    def search_people(self, scope: "PeopleScope", query: str, *,
                      exclude_email: Optional[str] = None, limit: int = 8) -> List[Dict]:
        """Accounts in `scope` matching `query`: a prefix of the email, the
        username, or a word of the display name. Never suspended, never without an
        email, never `exclude_email`. An empty query or scope matches nothing."""
        q = (query or "").strip().lower()
        if not q or scope.empty:
            return []
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        name = func.lower(func.coalesce(users.c.name, ""))
        conds = [
            users.c.email.isnot(None),
            users.c.email != "",
            users.c.suspended_at.is_(None),
            *scope.conds,
            or_(
                func.lower(users.c.email).like(f"{esc}%", escape="\\"),
                func.lower(users.c.username).like(f"{esc}%", escape="\\"),
                name.like(f"{esc}%", escape="\\"),
                name.like(f"% {esc}%", escape="\\"),
            ),
        ]
        exclude = normalize_email(exclude_email)
        if exclude:
            conds.append(func.lower(users.c.email) != exclude)
        stmt = (select(users.c.id, users.c.username, users.c.name, users.c.email, users.c.role).where(and_(*conds))
                .order_by(func.lower(func.coalesce(users.c.name, users.c.username)), users.c.id)
                .limit(max(1, int(limit))))
        with get_engine().connect() as conn:
            return [dict(r) for r in conn.execute(stmt).mappings()]

    def get_taggable_person(self, agent_names: List[str], email: str) -> Optional[Dict]:
        """The account behind `email` when it may be tagged with `agent_names`, else None."""
        email = normalize_email(email)
        if not email or not agent_names:
            return None
        stmt = select(*self._TAGGABLE_COLUMNS).where(and_(
            *self._taggable_conds(agent_names), func.lower(users.c.email) == email))
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return dict(row) if row else None

    def get_users_access_state(self, usernames) -> Dict[str, Dict]:
        """Current user rows for ``usernames``, keyed by username, in one query
        (abilityai/trinity-enterprise#863: the live-connection re-check). A
        username with no row is absent from the result."""
        names = sorted({u for u in usernames if u})
        if not names:
            return {}
        stmt = select(*self._USER_COLUMNS).where(users.c.username.in_(names))
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return {row["username"]: self._row_to_user_dict(row) for row in rows}

    def update_user_role(self, username: str, role: str) -> Optional[Dict]:
        """Update a user's role. Returns updated user or None if not found."""
        valid_roles = {"admin", "creator", "operator", "user"}
        if role not in valid_roles:
            raise ValueError(f"Invalid role '{role}'. Must be one of: {', '.join(sorted(valid_roles))}")
        stmt = (
            update(users)
            .where(users.c.username == username)
            .values(role=role, updated_at=utc_now_iso())
        )
        with get_engine().begin() as conn:
            result = conn.execute(stmt)
            if result.rowcount == 0:
                return None
        return self.get_user_by_username(username)

    # =========================================================================
    # Per-user GitHub PAT (ent#162)
    #
    # A user configures one GitHub token in their own settings; the agent-create
    # resolver (services/settings_service.resolve_github_pat) reads it live by
    # owner_id, so a non-admin is not confined to the admin PAT's repo scope.
    # Stored AES-256-GCM (Invariant #12), same envelope as the per-agent PAT.
    # Deliberately NOT part of _USER_COLUMNS / _row_to_user_dict — the token must
    # never ride the general user dict that flows to /api/users/me and friends;
    # only these dedicated accessors touch the column.
    # =========================================================================

    def _get_encryption_service(self):
        """Lazy-load encryption service (same pattern as GitPATMixin)."""
        from services.credential_encryption import CredentialEncryptionService
        return CredentialEncryptionService()

    def _encrypt_github_pat(self, pat: str) -> str:
        svc = self._get_encryption_service()
        return svc.encrypt({"github_pat": pat})

    def _decrypt_github_pat(self, encrypted: str) -> Optional[str]:
        try:
            svc = self._get_encryption_service()
            return svc.decrypt(encrypted).get("github_pat")
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                f"Failed to decrypt per-user GitHub PAT: {e}"
            )
            return None

    def get_user_github_pat(self, user_id: int) -> Optional[str]:
        """Decrypted per-user GitHub PAT, or None if unset / undecryptable."""
        stmt = select(users.c.github_pat_encrypted).where(users.c.id == user_id)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        if not row or not row["github_pat_encrypted"]:
            return None
        return self._decrypt_github_pat(row["github_pat_encrypted"])

    def set_user_github_pat(self, user_id: int, pat: str) -> bool:
        """Store an encrypted per-user PAT. True if the user row was updated."""
        encrypted = self._encrypt_github_pat(pat)
        stmt = (
            update(users)
            .where(users.c.id == user_id)
            .values(github_pat_encrypted=encrypted, updated_at=utc_now_iso())
        )
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount > 0

    def clear_user_github_pat(self, user_id: int) -> bool:
        """Clear the per-user PAT (revert this user to the global PAT)."""
        stmt = (
            update(users)
            .where(users.c.id == user_id)
            .values(github_pat_encrypted=None, updated_at=utc_now_iso())
        )
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount > 0

    def has_user_github_pat(self, user_id: int) -> bool:
        """True if the user has a personal GitHub PAT configured."""
        stmt = select(
            users.c.github_pat_encrypted.isnot(None).label("has_pat")
        ).where(users.c.id == user_id)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return bool(row and row["has_pat"])
