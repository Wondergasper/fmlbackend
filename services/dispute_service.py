"""Dispute service — dispute resolution and financial reconciliation.

Extracts payout calculation logic from the disputes router for testability.
"""

from database import supabase, supabase_admin


def calculate_vendor_payouts(dispute_id: str) -> list[dict]:
    """Calculate how much each vendor should receive when resolving a dispute.

    Returns a list of {vendor_id, amount_kobo} dicts prorated by order item value.
    """
    dispute_res = supabase_admin.table("disputes").select("order_id").eq("id", dispute_id).execute()
    if not dispute_res.data:
        raise ValueError("Dispute not found")
    order_id = dispute_res.data[0]["order_id"]

    items_res = (
        supabase_admin.table("order_items")
        .select("product_id, quantity, unit_price_kobo, products!inner(vendor_id)")
        .eq("order_id", order_id)
        .execute()
    )
    items = items_res.data or []

    # Group by vendor
    vendor_totals: dict[str, int] = {}
    total_value = 0
    for item in items:
        vid = item.get("products", {}).get("vendor_id")
        line = item.get("unit_price_kobo", 0) * item.get("quantity", 1)
        total_value += line
        if vid:
            vendor_totals[vid] = vendor_totals.get(vid, 0) + line

    order_res = supabase_admin.table("orders").select("total_kobo").eq("id", order_id).execute()
    order_total = order_res.data[0]["total_kobo"] if order_res.data else total_value

    # Prorate by vendor share
    payouts = []
    for vid, vtotal in vendor_totals.items():
        if total_value > 0:
            share = int(order_total * vtotal / total_value)
            payouts.append({"vendor_id": vid, "amount_kobo": share})
    return payouts


def resolve_dispute(dispute_id: str, actor_id: str, outcome: str, notes: str) -> dict:
    """Resolve through the same authorized atomic operation used by the API."""
    return supabase_admin.rpc("marketplace_resolve_dispute", {
        "p_dispute_id": dispute_id, "p_actor_id": actor_id,
        "p_outcome": outcome, "p_notes": notes,
    }).execute().data
