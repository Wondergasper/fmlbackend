"""Verified, idempotent wallet funding and payout requests."""
import logging
import re
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from dependencies import get_current_user, require_role
from database import supabase_admin
from services.email import send_wallet_topup_receipt
from services.notification_service import create_notification
from services.payments import initialize_paystack_transaction, verify_paystack_transaction, verify_paystack_webhook_signature

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/wallet", tags=["wallet"])
MIN_TOPUP_KOBO = 10_000
MAX_TOPUP_KOBO = 50_000_000

class TopupRequest(BaseModel):
    amount_kobo: int = Field(strict=True, ge=MIN_TOPUP_KOBO, le=MAX_TOPUP_KOBO)
    reference: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._=-]+$")

class PaystackInitRequest(BaseModel):
    amount_kobo: int = Field(strict=True, ge=MIN_TOPUP_KOBO, le=MAX_TOPUP_KOBO)

def wallet_change(user_id, amount, reference, kind, description):
    try:
        return supabase_admin.rpc("wallet_apply", {
            "p_user_id": user_id, "p_amount": amount, "p_reference": reference,
            "p_kind": kind, "p_description": description,
        }).execute().data
    except Exception as exc:
        message = str(exc)
        if "Insufficient wallet balance" in message:
            raise HTTPException(402, "Insufficient wallet balance.") from None
        if "Reference conflict" in message:
            raise HTTPException(409, "Payment reference already used for another operation.") from None
        logger.error("Wallet operation failed: %s", type(exc).__name__)
        raise HTTPException(503, "Wallet operation could not be completed. Retry with the same reference.") from None

async def notify_topup(user_id, amount, reference, balance):
    # Notification failures never change the outcome of a committed payment.
    try:
        result = await run_in_threadpool(lambda: supabase_admin.table("profiles").select("email, full_name").eq("id", user_id).execute())
        if result.data:
            profile = result.data[0]
            await run_in_threadpool(lambda: send_wallet_topup_receipt.delay(
                email=profile.get("email", ""), name=profile.get("full_name", "Customer"),
                amount_kobo=amount, reference=reference, new_balance_kobo=balance))
        await create_notification(user_id=user_id, title="Wallet Credited",
            message=f"NGN {amount / 100:,.2f} added to your wallet.", type="wallet", link="/dashboard/wallet",
            metadata={"amount_kobo": amount, "reference": reference, "new_balance_kobo": balance})
    except Exception as exc:
        logger.warning("Wallet notification failed: %s", type(exc).__name__)

async def process_payment(reference, user_id, expected_amount, background_tasks):
    if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9._=-]{1,200}", reference):
        raise HTTPException(400, "Invalid payment reference.")
    try:
        txn = await run_in_threadpool(verify_paystack_transaction, reference)
    except Exception:
        raise HTTPException(502, "Payment provider is temporarily unavailable.") from None
    metadata = txn.get("metadata")
    if txn.get("status") != "success":
        raise HTTPException(402, "Payment not successful.")
    if not isinstance(metadata, dict) or metadata.get("purpose") != "wallet_topup" or metadata.get("user_id") != user_id:
        raise HTTPException(400, "Payment metadata does not match user.")
    amount = txn.get("amount")
    if (txn.get("reference") != reference or txn.get("currency") != "NGN"
            or type(amount) is not int or not MIN_TOPUP_KOBO <= amount <= MAX_TOPUP_KOBO
            or (expected_amount is not None and amount != expected_amount)):
        raise HTTPException(400, "Payment reference, currency or amount does not match.")
    result = await run_in_threadpool(wallet_change, user_id, amount, reference, "TopUp", "Verified Paystack top-up")
    balance = result["new_balance_kobo"]
    if result["applied"]:
        background_tasks.add_task(notify_topup, user_id, amount, reference, balance)
    return {"status": "success", "message": "Payment verified and wallet updated.", "amount_added_kobo": amount if result["applied"] else 0,
            "new_balance_kobo": balance, "new_balance_naira": balance / 100, "formatted": f"NGN {balance / 100:,.2f}", "applied": result["applied"]}

@router.post("/topup")
@router.post("/paystack/verify")
async def topup_wallet(payload: TopupRequest, background_tasks: BackgroundTasks, user=Depends(require_role(["customer"]))):
    return await process_payment(payload.reference, user.id, payload.amount_kobo, background_tasks)

# Backward-compatible function name for callers importing the verification handler.
verify_paystack_topup = topup_wallet

@router.post("/paystack/init")
async def init_paystack_topup(payload: PaystackInitRequest, user=Depends(require_role(["customer"]))):
    profile = await run_in_threadpool(lambda: supabase_admin.table("profiles").select("email").eq("id", user.id).execute())
    if not profile.data:
        raise HTTPException(404, "Profile not found.")
    try:
        data = await run_in_threadpool(initialize_paystack_transaction, profile.data[0]["email"], payload.amount_kobo, user.id)
    except Exception:
        raise HTTPException(502, "Payment provider is temporarily unavailable.") from None
    return {key: data.get(key) for key in ("authorization_url", "access_code", "reference")}

@router.post("/paystack/webhook")
async def paystack_webhook(request: Request, background_tasks: BackgroundTasks):
    if not verify_paystack_webhook_signature(request.headers.get("x-paystack-signature", ""), await request.body()):
        raise HTTPException(401, "Invalid webhook signature.")
    try:
        event = await request.json()
        data = event.get("data") or {}
        metadata = data.get("metadata") or {}
        if event.get("event") != "charge.success" or not isinstance(metadata, dict) or metadata.get("purpose") != "wallet_topup":
            return {"received": True}
        reference, user_id = data.get("reference"), metadata.get("user_id")
        if not isinstance(reference, str) or not reference or not isinstance(user_id, str) or not user_id:
            raise ValueError()
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(400, "Invalid payment event.") from None
    await process_payment(reference, user_id, None, background_tasks)
    return {"received": True}

@router.post("/payout")
async def request_payout(payload: TopupRequest, user=Depends(require_role(["vendor", "rider", "driver", "courier"]))):
    profile = await run_in_threadpool(lambda: supabase_admin.table("profiles").select("bank_name, account_number, account_name").eq("id", user.id).execute())
    if not profile.data:
        raise HTTPException(404, "Profile not found.")
    if not all(profile.data[0].get(key) for key in ("bank_name", "account_number", "account_name")):
        raise HTTPException(400, "Configure your bank details before requesting a payout.")
    result = await run_in_threadpool(wallet_change, user.id, -payload.amount_kobo, payload.reference, "Payout", "Bank payout request")
    return {"message": "Payout request submitted successfully.", "amount_kobo": payload.amount_kobo,
            "new_balance_kobo": result["new_balance_kobo"], "status": "Pending", "applied": result["applied"]}

@router.get("/balance")
async def get_balance(user=Depends(get_current_user)):
    result = await run_in_threadpool(lambda: supabase_admin.table("profiles").select("wallet_balance").eq("id", user.id).execute())
    if not result.data:
        raise HTTPException(404, "Profile not found.")
    balance = result.data[0].get("wallet_balance", 0)
    return {"balance_kobo": balance, "balance_naira": balance / 100, "formatted": f"NGN {balance / 100:,.2f}"}

@router.get("/history")
async def get_wallet_history(user=Depends(get_current_user)):
    result = await run_in_threadpool(lambda: supabase_admin.table("wallet_transactions").select("*").eq("user_id", user.id).order("created_at", desc=True).limit(50).execute())
    return result.data or []
