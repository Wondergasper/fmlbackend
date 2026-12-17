"""Regression checks for verified funding and atomic settlement API boundaries."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock
import pytest
from fastapi import BackgroundTasks, HTTPException
from routers import wallet, orders, disputes, logistics


def txn(**changes):
    value = {"status": "success", "reference": "pay-1", "currency": "NGN", "amount": 10000,
             "metadata": {"purpose": "wallet_topup", "user_id": "buyer"}}
    value.update(changes)
    return value


@pytest.mark.parametrize("changes", [
    {"status": "failed"}, {"currency": "USD"}, {"amount": -1}, {"amount": True},
    {"amount": 10001}, {"reference": "other"}, {"metadata": {}},
    {"metadata": {"purpose": "wallet_topup", "user_id": "other"}},
])
def test_unverified_or_mismatched_payment_never_writes(monkeypatch, changes):
    db = MagicMock()
    monkeypatch.setattr(wallet, "supabase_admin", db)
    monkeypatch.setattr(wallet, "verify_paystack_transaction", lambda _: txn(**changes))
    with pytest.raises(HTTPException):
        asyncio.run(wallet.process_payment("pay-1", "buyer", 10000, BackgroundTasks()))
    db.rpc.assert_not_called()
    db.table.assert_not_called()


def test_provider_unavailable_never_writes(monkeypatch):
    db = MagicMock()
    monkeypatch.setattr(wallet, "supabase_admin", db)
    def fail(_): raise RuntimeError("private provider detail")
    monkeypatch.setattr(wallet, "verify_paystack_transaction", fail)
    with pytest.raises(HTTPException) as error:
        asyncio.run(wallet.process_payment("pay-1", "buyer", 10000, BackgroundTasks()))
    assert error.value.status_code == 502
    assert "private" not in error.value.detail
    db.rpc.assert_not_called()


@pytest.mark.parametrize("applied", [True, False])
def test_verified_credit_uses_one_rpc_and_replay_has_no_notification(monkeypatch, applied):
    db = MagicMock()
    db.rpc.return_value.execute.return_value.data = {"applied": applied, "new_balance_kobo": 15000}
    monkeypatch.setattr(wallet, "supabase_admin", db)
    monkeypatch.setattr(wallet, "verify_paystack_transaction", lambda _: txn())
    tasks = BackgroundTasks()
    result = asyncio.run(wallet.process_payment("pay-1", "buyer", 10000, tasks))
    assert result["status"] == "success"
    assert result["applied"] == applied
    assert result["amount_added_kobo"] == (10000 if applied else 0)
    assert len(tasks.tasks) == int(applied)
    db.rpc.assert_called_once_with("wallet_apply", {
        "p_user_id": "buyer", "p_amount": 10000, "p_reference": "pay-1",
        "p_kind": "TopUp", "p_description": "Verified Paystack top-up"})
    db.table.assert_not_called()


def test_missing_rpc_fails_closed(monkeypatch):
    db = MagicMock()
    db.rpc.return_value.execute.side_effect = RuntimeError("function missing")
    monkeypatch.setattr(wallet, "supabase_admin", db)
    monkeypatch.setattr(wallet, "verify_paystack_transaction", lambda _: txn())
    with pytest.raises(HTTPException) as error:
        asyncio.run(wallet.process_payment("pay-1", "buyer", 10000, BackgroundTasks()))
    assert error.value.status_code == 503
    db.table.assert_not_called()


def test_receipt_uses_named_arguments_and_failure_is_isolated(monkeypatch):
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [{"email": "buyer@example.com", "full_name": "Buyer"}]
    monkeypatch.setattr(wallet, "supabase_admin", db)
    receipt = MagicMock(side_effect=RuntimeError("queue unavailable"))
    monkeypatch.setattr(wallet.send_wallet_topup_receipt, "delay", receipt)
    asyncio.run(wallet.notify_topup("buyer", 10000, "pay-1", 15000))
    receipt.assert_called_once_with(email="buyer@example.com", name="Buyer", amount_kobo=10000, reference="pay-1", new_balance_kobo=15000)


@pytest.mark.parametrize("message,code", [("Access denied",403), ("Invalid order transition",409), ("Order not found",404), ("database offline",503)])
def test_order_rpc_errors_do_not_fall_back_to_separate_writes(monkeypatch, message, code):
    db = MagicMock()
    db.rpc.return_value.execute.side_effect = RuntimeError(message)
    monkeypatch.setattr(orders, "supabase_admin", db)
    with pytest.raises(HTTPException) as error:
        asyncio.run(orders.update_order_status("order", orders.OrderStatusUpdate(status="Delivered"), BackgroundTasks(), SimpleNamespace(id="rider")))
    assert error.value.status_code == code
    db.table.assert_not_called()


def test_order_retry_does_not_send_notifications(monkeypatch):
    db = MagicMock()
    db.rpc.return_value.execute.return_value.data = {"order": {"id": "order", "status": "Delivered"}, "changed": False}
    monkeypatch.setattr(orders, "supabase_admin", db)
    tasks = BackgroundTasks()
    asyncio.run(orders.update_order_status("order", orders.OrderStatusUpdate(status="Delivered"), tasks, SimpleNamespace(id="rider")))
    assert tasks.tasks == []
    db.table.assert_not_called()


def test_dispute_failure_never_partially_updates_from_api(monkeypatch):
    db = MagicMock()
    db.rpc.return_value.execute.side_effect = RuntimeError("recipient insert failed")
    monkeypatch.setattr(disputes, "supabase_admin", db)
    with pytest.raises(HTTPException) as error:
        asyncio.run(disputes.resolve_dispute("dispute", disputes.DisputeResolve(resolution_outcome="Split", resolution_notes="Reviewed"), SimpleNamespace(id="admin")))
    assert error.value.status_code == 503
    db.table.assert_not_called()


def test_payout_replay_uses_atomic_debit(monkeypatch):
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [{"bank_name":"Bank", "account_number":"123", "account_name":"Vendor"}]
    db.rpc.return_value.execute.return_value.data = {"applied":False,"new_balance_kobo":90000}
    monkeypatch.setattr(wallet,"supabase_admin",db)
    result=asyncio.run(wallet.request_payout(wallet.TopupRequest(amount_kobo=10000,reference="payout-1"),SimpleNamespace(id="vendor")))
    assert result["applied"] is False
    assert db.rpc.call_args.args[0] == "wallet_apply"
    assert db.rpc.call_args.args[1]["p_amount"] == -10000


def test_sql_and_plpgsql_parse():
    import pglast
    sql=Path('migrations_financial_integrity.sql').read_text(encoding='utf-8-sig')
    pglast.parse_sql(sql)
    pglast.parse_plpgsql(sql)

@pytest.mark.parametrize("valid_signature", [True, False])
def test_webhook_requires_signature_and_reverifies_payment(monkeypatch, valid_signature):
    import json
    from starlette.requests import Request
    event={"event":"charge.success","data":{"reference":"pay-1","metadata":{"purpose":"wallet_topup","user_id":"buyer"}}}
    async def receive(): return {"type":"http.request","body":json.dumps(event).encode(),"more_body":False}
    request=Request({"type":"http","method":"POST","path":"/wallet/paystack/webhook","headers":[]},receive)
    db=MagicMock()
    db.rpc.return_value.execute.return_value.data={"applied":False,"new_balance_kobo":15000}
    monkeypatch.setattr(wallet,"supabase_admin",db)
    verify=MagicMock(return_value=txn())
    monkeypatch.setattr(wallet,"verify_paystack_transaction",verify)
    monkeypatch.setattr(wallet,"verify_paystack_webhook_signature",lambda *_:valid_signature)
    if valid_signature:
        assert asyncio.run(wallet.paystack_webhook(request,BackgroundTasks()))=={"received":True}
        verify.assert_called_once_with("pay-1")
        db.rpc.assert_called_once()
    else:
        with pytest.raises(HTTPException) as error:
            asyncio.run(wallet.paystack_webhook(request,BackgroundTasks()))
        assert error.value.status_code==401
        verify.assert_not_called()
        db.rpc.assert_not_called()


def test_missing_webhook_override_uses_paystack_key(monkeypatch):
    import hmac, hashlib
    from services import payments
    monkeypatch.setattr(payments,"PAYSTACK_WEBHOOK_SECRET","test-secret")
    body=b'{"event":"charge.success"}'
    signature=hmac.new(b'test-secret',body,hashlib.sha512).hexdigest()
    assert payments.verify_paystack_webhook_signature(signature,body)
    assert not payments.verify_paystack_webhook_signature(signature,body+b'changed')
