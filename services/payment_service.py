"""Atomic wallet operations. Only trusted backend callers may invoke these helpers."""
from database import supabase_admin


def get_wallet_balance(user_id: str) -> int:
    result = supabase_admin.table("profiles").select("wallet_balance").eq("id", user_id).execute()
    if not result.data:
        raise ValueError("Profile not found")
    return result.data[0]["wallet_balance"]


def _apply(user_id, amount, reference, kind, description):
    result = supabase_admin.rpc("wallet_apply", {"p_user_id": user_id, "p_amount": amount,
        "p_reference": reference, "p_kind": kind, "p_description": description}).execute().data
    return result["new_balance_kobo"]


def credit_wallet(user_id: str, amount_kobo: int, reference: str, description: str = "TopUp") -> int:
    if type(amount_kobo) is not int or amount_kobo <= 0:
        raise ValueError("Amount must be a positive integer")
    return _apply(user_id, amount_kobo, reference, "Credit", description)


def debit_wallet(user_id: str, amount_kobo: int, reference: str, description: str = "Payment") -> int | None:
    if type(amount_kobo) is not int or amount_kobo <= 0:
        raise ValueError("Amount must be a positive integer")
    try:
        return _apply(user_id, -amount_kobo, reference, "Payment", description)
    except Exception as exc:
        if "Insufficient wallet balance" in str(exc):
            return None
        raise


def refund_wallet(user_id: str, amount_kobo: int, reference: str, description: str = "Refund") -> int:
    if type(amount_kobo) is not int or amount_kobo <= 0:
        raise ValueError("Amount must be a positive integer")
    return _apply(user_id, amount_kobo, reference, "Refund", description)
