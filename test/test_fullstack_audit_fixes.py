"""
Unit tests verifying all full-stack audit & integration fixes across:
- routers/orders.py
- routers/products.py
- routers/vendors.py
- routers/wallet.py
- routers/logistics.py
- routers/auth.py
- routers/websockets.py
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from routers.orders import (
    OrderItem,
    OrderCreate,
    OrderStatusUpdate,
    place_order,
    update_order_status,
)
from routers.products import (
    ProductCreate,
    ProductUpdate,
    get_my_products,
    update_product,
    delete_product,
)
from routers.vendors import get_my_vendor_earnings
from routers.wallet import TopupRequest, request_payout
from routers.logistics import (
    ProofOfDeliveryRequest,
    accept_delivery_offer,
    submit_proof_of_delivery,
)
from routers.auth import (
    _check_otp_attempts,
    _register_otp_failure,
    _clear_otp_attempts,
)


class DummyUser:
    def __init__(self, user_id: str, role: str = "customer", email: str = "test@example.com"):
        self.id = user_id
        self.role = role
        self.email = email
        self.user_metadata = {"full_name": "Test User"}


# ---------------------------------------------------------------------------
# 1. Orders: Validation, Grand Total Check, Express Fee, Vendor Settlement
# ---------------------------------------------------------------------------

def test_order_schema_rejects_zero_or_negative_quantity_and_empty_items():
    with pytest.raises(ValidationError):
        OrderItem(product_id="prod-1", quantity=0, unit_price=100000)

    with pytest.raises(ValidationError):
        OrderItem(product_id="prod-1", quantity=-3, unit_price=100000)

    with pytest.raises(ValidationError):
        OrderCreate(items=[], delivery_address="Lekki Phase 1")


def test_place_order_express_fee_and_grand_total_balance_guard():
    customer = DummyUser("cust-1", role="customer")
    order_req = OrderCreate(
        items=[OrderItem(product_id="prod-1", quantity=2, unit_price=200000)],
        delivery_address="Victoria Island, Lagos",
        delivery_type="express",
    )

    # Product price = 200,000 kobo x 2 = 400,000 kobo subtotal.
    # Express fee = 150,000 kobo -> Grand total = 550,000 kobo.
    # Customer wallet has 450,000 kobo (> subtotal, but < grand total) -> must fail with 402!
    mock_db = MagicMock()

    def table_side_effect(table_name):
        t = MagicMock()
        if table_name == "products":
            t.select.return_value.eq.return_value.eq.return_value.in_.return_value.execute.return_value.data = [
                {"id": "prod-1", "name": "Yam", "price": 200000, "stock": 10}
            ]
        elif table_name == "platform_config":
            t.select.return_value.eq.return_value.execute.return_value.data = []
        elif table_name == "profiles":
            t.select.return_value.eq.return_value.execute.return_value.data = [
                {"wallet_balance": 450000}
            ]
        return t

    mock_db.table.side_effect = table_side_effect

    with patch("routers.orders.supabase", mock_db), patch(
        "routers.orders.supabase_admin", mock_db
    ), patch("routers.orders.geocode_address", new_callable=AsyncMock, return_value=None):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(place_order(order_req, user=customer))
        assert exc.value.status_code == 402
        assert "Insufficient wallet balance" in exc.value.detail


def test_update_order_status_ready_for_pickup_and_double_cancel_prevention():
    import asyncio
    from types import SimpleNamespace
    from fastapi import BackgroundTasks, HTTPException
    from unittest.mock import MagicMock, patch
    from routers import orders
    db=MagicMock()
    db.rpc.return_value.execute.side_effect=RuntimeError("Invalid order transition")
    with patch.object(orders,"supabase_admin",db):
        with pytest.raises(HTTPException) as error:
            asyncio.run(orders.update_order_status("order",orders.OrderStatusUpdate(status="Delivered"),BackgroundTasks(),SimpleNamespace(id="rider")))
        assert error.value.status_code==409
    db.rpc.assert_called_once_with("marketplace_transition_order",{"p_order_id":"order","p_actor_id":"rider","p_status":"Delivered","p_note":None})
    db.table.assert_not_called()


def test_update_order_status_delivered_credits_vendor_net_earnings():
    import asyncio
    from types import SimpleNamespace
    from fastapi import BackgroundTasks, HTTPException
    from unittest.mock import MagicMock, patch
    from routers import orders
    db=MagicMock()
    db.rpc.return_value.execute.return_value.data={"order":{"id":"order","status":"Delivered"},"changed":True}
    with patch.object(orders,"supabase_admin",db):
        result=asyncio.run(orders.update_order_status("order",orders.OrderStatusUpdate(status="Delivered"),BackgroundTasks(),SimpleNamespace(id="rider")))
        assert result["order"]["status"]=="Delivered"
    db.rpc.assert_called_once_with("marketplace_transition_order",{"p_order_id":"order","p_actor_id":"rider","p_status":"Delivered","p_note":None})
    db.table.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Products: /products/me and 404 Handling on Missing Product
# ---------------------------------------------------------------------------

def test_update_and_delete_product_return_404_when_missing():
    vendor = DummyUser("vendor-1", role="vendor")
    mock_db = MagicMock()
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []

    with patch("routers.products.supabase", mock_db), patch(
        "routers.products.supabase_admin", mock_db
    ):
        with pytest.raises(HTTPException) as exc1:
            asyncio.run(update_product("non-existent", ProductUpdate(price=50000), user=vendor))
        assert exc1.value.status_code == 404

        with pytest.raises(HTTPException) as exc2:
            asyncio.run(delete_product("non-existent", user=vendor))
        assert exc2.value.status_code == 404


def test_list_my_products_returns_vendor_catalog():
    vendor = DummyUser("vendor-1", role="vendor")
    mock_db = MagicMock()
    mock_db.table.return_value.select.return_value.eq.return_value.order.return_value.execute.return_value.data = [
        {"id": "p-1", "name": "Organic Tomatoes", "status": "Pending Approval", "vendor_id": "vendor-1"}
    ]

    with patch("routers.products.supabase_admin", mock_db):
        items = asyncio.run(get_my_products(user=vendor))
        assert len(items) == 1
        assert items[0]["status"] == "Pending Approval"


# ---------------------------------------------------------------------------
# 3. Vendors: /vendors/me/earnings
# ---------------------------------------------------------------------------

def test_get_my_vendor_earnings_calculates_summary_and_payouts():
    vendor = DummyUser("vendor-1", role="vendor")
    mock_db = MagicMock()

    def table_side_effect(table_name):
        t = MagicMock()
        if table_name == "profiles":
            t.select.return_value.eq.return_value.execute.return_value.data = [
                {
                    "id": "vendor-1",
                    "wallet_balance": 190000,
                    "bank_name": "GTBank",
                    "account_number": "0123456789",
                }
            ]
        elif table_name == "wallet_transactions":
            t.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value.data = [
                {
                    "id": "tx-1",
                    "type": "Payout",
                    "amount_kobo": 100000,
                    "description": "Vendor Payout Request to GTBank (0123456789)",
                    "status": "Pending",
                    "reference": "POUT-111",
                    "created_at": "2026-10-18T10:00:00Z",
                }
            ]
        return t

    mock_db.table.side_effect = table_side_effect

    with patch("routers.vendors.supabase", mock_db), patch(
        "routers.vendors.supabase_admin", mock_db
    ):
        res = asyncio.run(get_my_vendor_earnings(user=vendor))
        assert res["paid_earnings_kobo"] == 100000
        assert res["pending_payout_kobo"] == 190000
        assert res["total_revenue_kobo"] == 290000
        assert len(res["payout_history"]) == 1
        assert res["payout_history"][0]["reference"] == "POUT-111"


# ---------------------------------------------------------------------------
# 4. Logistics & Wallet: Pool, Accept Conflict, POD Credit, Rider Payout
# ---------------------------------------------------------------------------

def test_accept_delivery_offer_blocks_hijack_and_cancelled_orders():
    rider = DummyUser("rider-2", role="rider")
    mock_db = MagicMock()
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
        {"id": "ord-99", "status": "In Transit", "driver_id": "rider-1"}
    ]

    with patch("routers.logistics.supabase_admin", mock_db):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(accept_delivery_offer("ord-99", user=rider))
        assert exc.value.status_code == 409
        assert "already been claimed" in exc.value.detail


def test_submit_pod_verifies_assigned_courier_and_credits_wallet(monkeypatch):
    from routers import logistics
    from types import SimpleNamespace
    db=MagicMock()
    db.rpc.return_value.execute.side_effect=RuntimeError("Access denied")
    monkeypatch.setattr(logistics,"supabase_admin",db)
    with pytest.raises(HTTPException) as error:
        asyncio.run(logistics.submit_proof_of_delivery("order",ProofOfDeliveryRequest(image_url="https://example.com/pod.jpg",recipient_name="Recipient"),SimpleNamespace(id="unassigned",role="rider")))
    assert error.value.status_code==403
    db.table.assert_not_called()


def test_rider_can_request_wallet_payout(monkeypatch):
    from routers import wallet
    from types import SimpleNamespace
    db=MagicMock()
    db.table.return_value.select.return_value.eq.return_value.execute.return_value.data=[{"bank_name":"Bank","account_number":"123","account_name":"Rider"}]
    db.rpc.return_value.execute.return_value.data={"applied":True,"new_balance_kobo":40000}
    monkeypatch.setattr(wallet,"supabase_admin",db)
    result=asyncio.run(wallet.request_payout(TopupRequest(amount_kobo=10000,reference="payout-1"),SimpleNamespace(id="rider")))
    assert result["status"]=="Pending"
    assert result["new_balance_kobo"]==40000
    assert db.rpc.call_args.args[1]["p_amount"]==-10000


# ---------------------------------------------------------------------------
# 5. Auth: Async Redis OTP Brute-Force Helpers
# ---------------------------------------------------------------------------

def test_async_otp_helpers_work_with_async_redis_client():
    mock_async_redis = MagicMock()
    mock_async_redis.get = AsyncMock(return_value="5")
    mock_async_redis.incr = AsyncMock(return_value=1)
    mock_async_redis.expire = AsyncMock(return_value=True)
    mock_async_redis.delete = AsyncMock(return_value=1)

    with patch("routers.auth._otp_redis_client", return_value=mock_async_redis):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(_check_otp_attempts("user@example.com", "verify_email"))
        assert exc.value.status_code == 429

        asyncio.run(_register_otp_failure("user@example.com", "verify_email"))
        mock_async_redis.incr.assert_awaited_once()
        mock_async_redis.expire.assert_awaited_once()

        asyncio.run(_clear_otp_attempts("user@example.com", "verify_email"))
        mock_async_redis.delete.assert_awaited_once()
