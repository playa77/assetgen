"""OpenRouter credential resolution with optional OS keyring storage.

Precedence is environment, then optional OS keyring, then a hidden per-session
value. No credential is ever written to settings or project files.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from assetgen.domain.errors import ValidationFailed

try:  # pragma: no cover - import availability is environment dependent
    import keyring
except Exception:  # pragma: no cover - optional dependency failure
    keyring = None  # type: ignore[assignment]

ENV_VAR = "OPENROUTER_API_KEY"
SERVICE_NAME = "AssetGen"
ACCOUNT_NAME = "openrouter_api_key"

_DEFAULT = object()


class CredentialService:
    """Provide the OpenRouter key without persisting it in plaintext files."""

    ENV_VAR = ENV_VAR
    SERVICE_NAME = SERVICE_NAME
    ACCOUNT_NAME = ACCOUNT_NAME

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        keyring_backend: Any = _DEFAULT,
    ) -> None:
        self._env = env
        self._keyring_override = keyring_backend
        self._session_key: str | None = None

    def _backend(self) -> Any:
        if self._keyring_override is _DEFAULT:
            return keyring
        return self._keyring_override

    def _environment_value(self) -> str | None:
        source = self._env if self._env is not None else os.environ
        try:
            value = source.get(ENV_VAR)
        except Exception:
            return None
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def _keyring_value(self) -> str | None:
        backend = self._backend()
        if backend is not None:
            try:
                stored = backend.get_password(SERVICE_NAME, ACCOUNT_NAME)
            except Exception:
                stored = None
            if isinstance(stored, str) and stored.strip():
                return stored.strip()
        return None

    def get_openrouter_key(self) -> str | None:
        """Return the active key using environment > keyring > session order."""

        environment_value = self._environment_value()
        if environment_value is not None:
            return environment_value

        keyring_value = self._keyring_value()
        if keyring_value is not None:
            return keyring_value

        if self._session_key is not None:
            return self._session_key
        return None

    def openrouter_key_source(self) -> str | None:
        """Report where the active key comes from without returning the key."""

        if self._environment_value() is not None:
            return "environment"
        if self._keyring_value() is not None:
            return "keyring"
        if self._session_key is not None:
            return "session"
        return None

    def set_openrouter_key(self, value: str | None, remember: bool) -> None:
        """Set or clear the key.

        ``remember=True`` attempts the OS keyring and still keeps a session
        fallback when the keyring is unavailable. ``remember=False`` removes any
        stored keyring credential and uses only the hidden session value. An
        empty or ``None`` value clears both.
        """

        if not isinstance(remember, bool):
            raise ValidationFailed("remember must be a boolean")
        if value is None:
            key = ""
        elif isinstance(value, str):
            key = value.strip()
        else:
            raise ValidationFailed("OpenRouter API key must be a string or None")

        backend = self._backend()
        if key == "":
            if backend is not None:
                try:
                    backend.delete_password(SERVICE_NAME, ACCOUNT_NAME)
                except Exception:
                    pass
            self._session_key = None
            return

        if remember:
            if backend is not None:
                try:
                    backend.set_password(SERVICE_NAME, ACCOUNT_NAME, key)
                except Exception:
                    pass
            self._session_key = key
        else:
            if backend is not None:
                try:
                    backend.delete_password(SERVICE_NAME, ACCOUNT_NAME)
                except Exception:
                    pass
            self._session_key = key

    def clear_session(self) -> None:
        """Forget the hidden per-session fallback (does not touch keyring/env)."""

        self._session_key = None
