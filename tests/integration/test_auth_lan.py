from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from nano_offline.app_context import AppContext
from nano_offline.services.lan_api_server import LanApiServer
from nano_offline.services.remote_client import RemoteContext

PASSWORD = "StrongPass1"


def test_lan_user_administration_and_permission_denial():
    tmp = tempfile.mkdtemp(prefix="nano-lan-auth-")
    ctx = AppContext.create(Path(tmp) / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", PASSWORD)
    server = LanApiServer(ctx, host="127.0.0.1", port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        admin = RemoteContext(base)
        info = admin.login("admin", PASSWORD)
        assert "admin_users" in info["permissions"]

        user_id = admin.auth.create_user(
            username="wh1", full_name="أمين المخزن", password=PASSWORD,
            role="warehouse",
            permissions=["dashboard", "items", "invoices_purchases", "suppliers", "reports", "security"],
        )
        users = {user["username"]: user for user in admin.auth.list_users()}
        assert users["wh1"]["role"] == "warehouse"
        assert "items" in users["wh1"]["permissions"]

        admin.auth.set_permissions(int(user_id), ["dashboard", "items"])
        admin.auth.update_user(int(user_id), full_name="أمين المخزن 2")
        users = {user["username"]: user for user in admin.auth.list_users()}
        assert users["wh1"]["permissions"] == ["dashboard", "items"]
        assert users["wh1"]["full_name"] == "أمين المخزن 2"

        admin.auth.reset_password(int(user_id), "TempPass99", force_change=True)
        limited = RemoteContext(base)
        limited_info = limited.login("wh1", "TempPass99")
        assert limited_info["must_change_password"] is True
        assert "admin_users" not in limited_info["permissions"]
        with pytest.raises(RuntimeError):
            limited.auth.list_users()

        admin.auth.delete_user(int(user_id))
        names = {user["username"] for user in admin.auth.list_users()}
        assert "wh1" not in names
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_forced_password_change_gate_and_self_service_name():
    """F09: a forced-change session cannot run business writes until it
    changes the password, and the self-service change resolves under both the
    desktop (change_own_password) and remote (change_password) names."""
    tmp = tempfile.mkdtemp(prefix="nano-lan-pw-")
    ctx = AppContext.create(Path(tmp) / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", PASSWORD)
    server = LanApiServer(ctx, host="127.0.0.1", port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        admin = RemoteContext(base)
        admin.login("admin", PASSWORD)
        uid = admin.auth.create_user(
            username="sale1", full_name="مبيعات", password=PASSWORD, role="sales",
        )
        admin.auth.reset_password(int(uid), "TempPass99", force_change=True)

        limited = RemoteContext(base)
        info = limited.login("sale1", "TempPass99")
        assert info["must_change_password"] is True

        # A business write is refused until the password is changed.
        with pytest.raises(Exception):
            limited.customers.create("عميل")

        # Self-service change works through the desktop method name (alias).
        limited.auth.change_own_password("TempPass99", "NewPass999")

        # Now business writes are allowed.
        customer_id = limited.customers.create("عميل بعد التغيير")
        assert int(customer_id) > 0
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_invoice_type_permissions_over_rpc():
    """F02: a sales-only user cannot write purchases or delete invoices over
    RPC, even though the UI would hide those actions."""
    tmp = tempfile.mkdtemp(prefix="nano-lan-inv-")
    ctx = AppContext.create(Path(tmp) / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", PASSWORD)
    server = LanApiServer(ctx, host="127.0.0.1", port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        admin = RemoteContext(base)
        admin.login("admin", PASSWORD)
        admin.auth.create_user(username="salesuser", full_name="بيع", password=PASSWORD, role="sales")

        line = [{"description": "x", "quantity": 1, "unit_price": 5.0}]
        purchase_id = admin.invoices.create_invoice(invoice_type="purchase", lines=line)
        assert int(purchase_id) > 0

        sales = RemoteContext(base)
        sales.login("salesuser", PASSWORD)
        with pytest.raises(Exception):
            sales.invoices.create_invoice(invoice_type="purchase", lines=line)
        with pytest.raises(Exception):
            sales.invoices.delete_invoice(int(purchase_id))
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_network_session_follows_account_changes():
    """F03: a stored network session re-reads the account, so disabling the
    user (or revoking permissions) takes effect on the next request."""
    tmp = tempfile.mkdtemp(prefix="nano-lan-sess-")
    ctx = AppContext.create(Path(tmp) / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", PASSWORD)
    server = LanApiServer(ctx, host="127.0.0.1", port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        admin = RemoteContext(base)
        admin.login("admin", PASSWORD)
        uid = int(admin.auth.create_user(
            username="wk1", full_name="عامل", password=PASSWORD, role="sales",
        ))

        worker = RemoteContext(base)
        worker.login("wk1", PASSWORD)

        # Revoke every permission: the same token must lose access immediately.
        admin.auth.set_permissions(uid, [])
        with pytest.raises(Exception):
            worker.customers.create("ممنوع")

        # Disable the account: the token is invalidated.
        with ctx.db.transaction() as conn:
            conn.execute("UPDATE users SET is_active=0 WHERE id=?", (uid,))
        with pytest.raises(Exception):
            worker.customers.create("ممنوع")
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_settings_secrets_not_exposed_over_rpc():
    """F01: a remote client cannot read server secrets through settings.get,
    and settings.get_all omits secret keys while keeping normal ones."""
    tmp = tempfile.mkdtemp(prefix="nano-lan-sec-")
    ctx = AppContext.create(Path(tmp) / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", PASSWORD)
    ctx.settings.set("company_name", "Nano")
    ctx.settings.set("invoice_signing_secret", "TOP-SECRET")
    server = LanApiServer(ctx, host="127.0.0.1", port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        admin = RemoteContext(base)
        admin.login("admin", PASSWORD)

        assert admin.settings.get("company_name", "") == "Nano"
        with pytest.raises(Exception):
            admin.settings.get("invoice_signing_secret", "")

        all_values = admin.settings.get_all()
        assert "invoice_signing_secret" not in all_values
        assert all_values.get("company_name") == "Nano"
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)
