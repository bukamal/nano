"""ClientAuth self-service password change keeps the local session in sync."""
from __future__ import annotations

from nano_offline.services.auth_service import UserSession
from nano_offline.services.client_auth import ClientAuth


class _FakeTransport:
    def __init__(self):
        self.calls: list[tuple] = []

    def call(self, service, method, **kwargs):
        self.calls.append((service, method, kwargs))
        return None


def _session(flag: bool) -> UserSession:
    return UserSession(1, "user", "User", "sales", frozenset({"dashboard"}), flag)


def test_change_password_clears_local_must_change_flag():
    transport = _FakeTransport()
    auth = ClientAuth(transport)
    auth._session = _session(True)

    auth.change_password("OldPass123", "NewPass123")

    assert transport.calls == [
        ("auth", "change_password", {"current_password": "OldPass123", "new_password": "NewPass123"})
    ]
    assert auth.current().must_change_password is False


def test_change_own_password_alias_also_syncs():
    transport = _FakeTransport()
    auth = ClientAuth(transport)
    auth._session = _session(True)
    # The desktop UI name resolves to the same method.
    auth.change_own_password("OldPass123", "NewPass123")
    assert auth.current().must_change_password is False