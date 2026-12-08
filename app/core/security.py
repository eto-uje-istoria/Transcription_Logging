"""Verify the sole administrator and sign short-lived authentication tokens."""

import secrets
from datetime import timedelta
from threading import Lock
from time import monotonic

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.base import utc_now
from app.db.models import AdminUser

_ALGORITHM = "HS256"
_ISSUER = "meeting-transcription-service"


class AdminAuth:
    """Own administrator credentials and stateless JWT operations."""

    def __init__(self, settings: Settings, factory: sessionmaker[Session]):
        """Bind validated signing settings and a short-lived session factory."""
        self.settings = settings
        self.factory = factory
        self.hasher = PasswordHasher()
        # A missing user still incurs a password verification.
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe(32))

    def bootstrap(self) -> None:
        """Create the singleton once, keeping the stored credentials on restart."""
        with self.factory() as session:
            if session.get(AdminUser, 1) is not None:
                return
        password_hash = self._new_hash()
        with self.factory.begin() as session:
            session.execute(
                insert(AdminUser)
                .values(
                    id=1,
                    username=self.settings.admin_username,
                    password_hash=password_hash,
                )
                .on_conflict_do_nothing(index_elements=[AdminUser.id])
            )

    def rotate_password(self) -> None:
        """Replace the hash and invalidate previous tokens using the update timestamp."""
        password_hash = self._new_hash()
        with self.factory.begin() as session:
            admin = session.get(AdminUser, 1)
            if admin is None:
                raise RuntimeError("Initialize the administrator before rotating credentials")
            admin.password_hash = password_hash
            admin.updated_at = utc_now()

    def login(self, username: str, password: str) -> str | None:
        """Return a signed token only when both credentials match."""
        with self.factory() as session:
            admin = session.get(AdminUser, 1)
        password_hash = admin.password_hash if admin is not None else self.dummy_hash
        try:
            valid = self.hasher.verify(password_hash, password)
        except (InvalidHashError, VerificationError):
            return None
        if (
            not valid
            or admin is None
            or not secrets.compare_digest(username.encode(), admin.username.encode())
        ):
            return None

        now = utc_now()
        return jwt.encode(
            {
                "sub": admin.username,
                "iat": now,
                "exp": now + timedelta(minutes=self.settings.jwt_ttl_minutes),
                "iss": _ISSUER,
                "ver": admin.updated_at.isoformat(),
            },
            self.settings.jwt_secret.get_secret_value(),
            algorithm=_ALGORITHM,
        )

    def identity(self, token: str) -> str | None:
        """Verify signature, lifetime and the current administrator identity."""
        try:
            claims = jwt.decode(
                token,
                self.settings.jwt_secret.get_secret_value(),
                algorithms=[_ALGORITHM],
                issuer=_ISSUER,
                options={"require": ["sub", "iat", "exp", "iss", "ver"]},
            )
        except jwt.InvalidTokenError:
            return None
        with self.factory() as session:
            admin = session.get(AdminUser, 1)
            if (
                admin
                and claims["sub"] == admin.username
                and claims["ver"] == admin.updated_at.isoformat()
            ):
                return admin.username
        return None

    def _new_hash(self) -> str:
        password = self.settings.admin_password.get_secret_value()
        if len(password.strip()) < 12:
            raise RuntimeError("ADMIN_PASSWORD must contain at least 12 characters")
        return self.hasher.hash(password)


class LoginLimiter:
    """A bounded in-process fixed window for the one API instance."""

    def __init__(self) -> None:
        """Initialize the global and per-client budgets."""
        self._lock = Lock()
        self._window_end = 0.0
        self._attempts: dict[str, int] = {}
        self._total = 0

    def allow(self, client: str) -> bool:
        """Allow up to ten attempts per address and sixty service-wide per minute."""
        with self._lock:
            now = monotonic()
            if now >= self._window_end:
                self._window_end = now + 60
                self._attempts.clear()
                self._total = 0
            attempts = self._attempts.get(client, 0)
            if self._total >= 60 or attempts >= 10:
                return False
            self._attempts[client] = attempts + 1
            self._total += 1
            return True
