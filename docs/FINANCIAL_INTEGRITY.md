# Financial integrity deployment

Apply `migrations_marketplace.sql` first, then `migrations_financial_integrity.sql`
in Supabase before deploying this API. The API fails closed when the new RPCs
are missing. Back up and audit existing wallet balances and duplicate ledger
references: this migration prevents new duplicate processing, but does not
reverse historical credits or repair partial historical transactions.

Both `/wallet/topup` and `/wallet/paystack/verify` now verify the payment with
Paystack and require the supplied amount to match the verified NGN amount.
Webhook processing uses the same verification and atomic operation. Retries
return `applied: false` without crediting again. Payout requests require real
bank details for every role and use the reference as an idempotency key.

Order transitions are forward only, with Delivered and Cancelled terminal.
Riders must be assigned to the order. Settlement/refund and the status update
commit together; errors roll the whole transaction back.

Celery now defaults to queued execution. Configure CELERY_BROKER_URL and
CELERY_RESULT_BACKEND and run `celery -A celery_app.celery_app worker --loglevel=info`.
For local development only, set CELERY_TASK_ALWAYS_EAGER=true if no worker is used.

Before production, verify concurrent funding, webhook/verification replay,
insufficient-balance payouts and settlement failure rollback on a staging database.

Proof-of-delivery now settles vendor earnings and credits the assigned rider in
one transaction. Other routes cannot directly mark an order Delivered or Cancelled
or reopen a terminal order; a database trigger enforces this across routes.

Dispute financial outcomes commit every recipient payment, the audit note and
resolution together. Split allocates the full budget using integer arithmetic,
including any rounding remainder. Refund Buyer restores stock and cancels the
order; Release to Vendor and Split make it terminal as Delivered. Already settled
historical orders return HTTP 409 and require manual reconciliation, because
blindly crediting another refund or vendor payout would duplicate settlement.
Existing bad historical balances are not automatically corrected.

Run offline checks with `.venv-marketplace/Scripts/python.exe test/run_offline.py`.
The runner uses dummy Supabase credentials, eager tasks, and blocks external HTTP
and SMTP. SQL and PL/pgSQL parser checks do not replace executing the migration
and verifying rollback/concurrency against the real schema in staging.
