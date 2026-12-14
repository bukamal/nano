import pytest

from nano_offline.app_context import AppContext
from nano_offline.core import remote_settings
from nano_offline.core.local_prefs import LocalPrefs
from nano_offline.services.hybrid_context import ClientUnavailable, context_for
from nano_offline.services.invoice_service import InvoiceLineInput
from nano_offline.services.lan_api_server import LanApiServer


def test_two_terminals_share_sale_and_edit_without_local_postings(tmp_path):
    store = AppContext.create(tmp_path / 'store.db')
    store.auth.create_initial_admin('admin', 'المدير', 'TestOnly123')
    item = store.items.create(name='تمر', quantity=15, selling_price=5, purchase_price=2)
    server = LanApiServer(store, host='127.0.0.1', port=0, token='store-test')
    server.start()
    prefs = LocalPrefs(tmp_path / 'prefs.json')
    phone_db = tmp_path / 'phone.db'
    try:
        prefs.set_many({remote_settings.MODE_KEY: '1', remote_settings.SERVER_URL_KEY: f'127.0.0.1:{server.port}'})
        with pytest.raises(ClientUnavailable):
            context_for(phone_db, prefs)
        assert not phone_db.exists()
        prefs.set(remote_settings.SERVER_TOKEN_KEY, 'store-test')
        phone = context_for(phone_db, prefs)
        other = context_for(tmp_path / 'other.db', prefs)
        for terminal in (phone, other):
            terminal.auth.login('admin', 'TestOnly123')
        line = InvoiceLineInput(description='تمر', item_id=item, quantity=3, unit_price=5)
        invoice = phone.invoices.create_invoice(invoice_type='sale', lines=[line], paid_amount=15)
        assert other.invoices.get_invoice(invoice)['total'] == 15
        assert store.items.get(item)['quantity'] == 12
        line.quantity = 2
        phone.invoices.update_invoice(invoice, invoice_type='sale', lines=[line], paid_amount=10)
        assert other.invoices.get_invoice(invoice)['total'] == 10
        assert store.items.get(item)['quantity'] == 13
        assert other.dashboard.summary()['cash'] == store.dashboard.summary()['cash']
        assert AppContext.create(phone_db).invoices.list_invoices() == []
    finally:
        server.stop()
    with pytest.raises(ClientUnavailable):
        context_for(phone_db, prefs)
