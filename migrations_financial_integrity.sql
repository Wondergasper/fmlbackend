-- Apply after migrations_marketplace.sql, before deploying the updated API.
BEGIN;
CREATE TABLE IF NOT EXISTS public.wallet_operations (
 reference text PRIMARY KEY,
 user_id uuid NOT NULL REFERENCES public.profiles(id),
 amount bigint NOT NULL,
 kind text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.wallet_operations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.wallet_operations FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.wallet_operations TO service_role;

CREATE OR REPLACE FUNCTION public.wallet_apply(
 p_user_id uuid, p_amount bigint, p_reference text, p_kind text, p_description text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE op public.wallet_operations; bal bigint; tx record;
BEGIN
 IF p_kind IS NULL OR p_amount IS NULL OR p_amount=0 OR p_reference IS NULL OR length(trim(p_reference))=0
    OR p_kind NOT IN ('TopUp','Payout','Credit','Refund','Payment') THEN
  RAISE EXCEPTION 'Invalid wallet operation';
 END IF;
 IF (p_kind IN ('TopUp','Credit','Refund') AND p_amount<0)
    OR (p_kind IN ('Payout','Payment') AND p_amount>0) THEN RAISE EXCEPTION 'Invalid wallet direction'; END IF;
 -- Serialize references across users and across webhook/verification requests.
 PERFORM pg_advisory_xact_lock(hashtextextended(p_reference, 0));
 SELECT * INTO op FROM public.wallet_operations WHERE reference=p_reference;
 IF FOUND THEN
  IF op.user_id<>p_user_id OR op.amount<>p_amount OR op.kind<>p_kind THEN RAISE EXCEPTION 'Reference conflict'; END IF;
  SELECT wallet_balance INTO bal FROM public.profiles WHERE id=p_user_id;
  RETURN jsonb_build_object('applied',false,'new_balance_kobo',bal);
 END IF;
 -- Existing ledger entries must never be credited again after upgrading.
 FOR tx IN SELECT user_id,amount_kobo,type FROM public.wallet_transactions WHERE reference=p_reference LOOP
  IF tx.user_id<>p_user_id OR abs(tx.amount_kobo)<>abs(p_amount) OR tx.type<>p_kind THEN RAISE EXCEPTION 'Reference conflict'; END IF;
  SELECT wallet_balance INTO bal FROM public.profiles WHERE id=p_user_id;
  RETURN jsonb_build_object('applied',false,'new_balance_kobo',bal);
 END LOOP;
 SELECT wallet_balance INTO bal FROM public.profiles WHERE id=p_user_id FOR UPDATE;
 IF NOT FOUND OR bal IS NULL THEN RAISE EXCEPTION 'Profile not found'; END IF;
 IF bal+p_amount<0 THEN RAISE EXCEPTION 'Insufficient wallet balance'; END IF;
 INSERT INTO public.wallet_operations(reference,user_id,amount,kind) VALUES(p_reference,p_user_id,p_amount,p_kind);
 UPDATE public.profiles SET wallet_balance=wallet_balance+p_amount WHERE id=p_user_id RETURNING wallet_balance INTO bal;
 INSERT INTO public.wallet_transactions(user_id,type,amount_kobo,reference,status,description)
 VALUES(p_user_id,p_kind,abs(p_amount),p_reference,CASE WHEN p_kind='Payout' THEN 'Pending' ELSE 'Success' END,p_description);
 RETURN jsonb_build_object('applied',true,'new_balance_kobo',bal);
END; $$;
REVOKE ALL ON FUNCTION public.wallet_apply(uuid,bigint,text,text,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.wallet_apply(uuid,bigint,text,text,text) TO service_role;

CREATE OR REPLACE FUNCTION public.marketplace_transition_order(
 p_order_id uuid, p_actor_id uuid, p_status text, p_note text DEFAULT NULL
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE ord public.orders; actor public.profiles; item record;
BEGIN
 SELECT * INTO ord FROM public.orders WHERE id=p_order_id FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Order not found'; END IF;
 SELECT * INTO actor FROM public.profiles WHERE id=p_actor_id;
 IF NOT FOUND OR actor.status IS DISTINCT FROM 'Active' THEN RAISE EXCEPTION 'Access denied'; END IF;
 IF actor.role='customer' THEN
  IF ord.customer_id<>p_actor_id OR p_status<>'Cancelled' OR ord.status NOT IN ('Pending','Processing') THEN RAISE EXCEPTION 'Access denied'; END IF;
 ELSIF actor.role='vendor' THEN
  IF NOT EXISTS(SELECT 1 FROM public.order_items oi JOIN public.products p ON p.id=oi.product_id
                WHERE oi.order_id=p_order_id AND p.vendor_id=p_actor_id) THEN RAISE EXCEPTION 'Access denied'; END IF;
 ELSIF actor.role IN ('rider','driver','courier') THEN
  IF ord.driver_id IS DISTINCT FROM p_actor_id OR p_status NOT IN ('Processing','In Transit','Delivered') THEN RAISE EXCEPTION 'Access denied'; END IF;
 ELSIF actor.role IS NULL OR actor.role NOT IN ('admin','superadmin','logist') THEN RAISE EXCEPTION 'Access denied'; END IF;
 IF ord.status=p_status THEN RETURN jsonb_build_object('order',to_jsonb(ord),'changed',false); END IF;
 IF EXISTS (SELECT 1 FROM public.disputes WHERE order_id=p_order_id AND status='Resolved' AND resolution_outcome IN ('Refund Buyer','Release to Vendor','Split')) THEN RAISE EXCEPTION 'Invalid order transition'; END IF;
 IF ord.status IN ('Delivered','Cancelled') OR NOT (
   (ord.status='Pending' AND p_status IN ('Processing','Cancelled')) OR
   (ord.status='Processing' AND p_status IN ('Ready for Pickup','In Transit','Cancelled')) OR
   (ord.status='Ready for Pickup' AND p_status IN ('In Transit','Cancelled')) OR
   (ord.status='In Transit' AND p_status IN ('Delivered','Cancelled'))
 ) THEN RAISE EXCEPTION 'Invalid order transition'; END IF;
 -- A dispute owns settlement until resolved, avoiding conflicting reconciliation.
 IF p_status IN ('Delivered','Cancelled') AND EXISTS (
  SELECT 1 FROM public.disputes WHERE order_id=p_order_id AND status NOT IN ('Resolved','Closed')
 ) THEN RAISE EXCEPTION 'Order has an open dispute'; END IF;
 -- Lock recipient profiles in deterministic order before applying wallet entries.
 PERFORM id FROM public.profiles WHERE id=ord.customer_id OR id IN (
   SELECT p.vendor_id FROM public.order_items oi JOIN public.products p ON p.id=oi.product_id WHERE oi.order_id=p_order_id
 ) ORDER BY id FOR UPDATE;
 IF p_status='Delivered' THEN
  FOR item IN SELECT p.vendor_id, sum((oi.quantity::bigint*oi.unit_price_kobo*95)/100)::bigint AS amount
    FROM public.order_items oi JOIN public.products p ON p.id=oi.product_id
    WHERE oi.order_id=p_order_id GROUP BY p.vendor_id ORDER BY p.vendor_id LOOP
   IF item.amount>0 THEN
    PERFORM public.wallet_apply(item.vendor_id,item.amount,'earning_order_'||p_order_id||'_'||left(item.vendor_id::text,6),'Credit','Delivered order earnings');
   END IF;
  END LOOP;
 ELSIF p_status='Cancelled' THEN
  FOR item IN SELECT product_id,sum(quantity)::bigint AS quantity FROM public.order_items
   WHERE order_id=p_order_id GROUP BY product_id ORDER BY product_id LOOP
   UPDATE public.products SET stock=stock+item.quantity WHERE id=item.product_id;
   IF NOT FOUND THEN RAISE EXCEPTION 'Product not found'; END IF;
  END LOOP;
  PERFORM public.wallet_apply(ord.customer_id,ord.total_kobo,'refund_order_'||p_order_id,'Refund','Cancelled order refund');
 END IF;
 PERFORM set_config('farmers_market.settling_order',p_order_id::text,true);
 UPDATE public.orders SET status=p_status,status_note=coalesce(p_note,status_note) WHERE id=p_order_id RETURNING * INTO ord;
 RETURN jsonb_build_object('order',to_jsonb(ord),'changed',true);
END; $$;
REVOKE ALL ON FUNCTION public.marketplace_transition_order(uuid,uuid,text,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.marketplace_transition_order(uuid,uuid,text,text) TO service_role;
CREATE OR REPLACE FUNCTION public.marketplace_resolve_dispute(
 p_dispute_id uuid, p_actor_id uuid, p_outcome text, p_notes text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE disp public.disputes; ord public.orders; item record;
 budget bigint; total_weight numeric; paid bigint:=0; portion bigint; remaining integer;
BEGIN
 IF NOT EXISTS(SELECT 1 FROM public.profiles WHERE id=p_actor_id AND role IN ('admin','superadmin') AND status='Active') THEN RAISE EXCEPTION 'Access denied'; END IF;
 IF p_outcome IS NULL OR p_outcome NOT IN ('Refund Buyer','Release to Vendor','Split','Closed','Dismissed') OR length(trim(coalesce(p_notes,'')))=0 THEN RAISE EXCEPTION 'Invalid resolution'; END IF;
 -- All order settlement paths take the order lock before dispute/profile locks.
 SELECT o.* INTO ord FROM public.orders o JOIN public.disputes d ON d.order_id=o.id WHERE d.id=p_dispute_id FOR UPDATE OF o;
 IF NOT FOUND THEN RAISE EXCEPTION 'Dispute or order not found'; END IF;
 SELECT * INTO disp FROM public.disputes WHERE id=p_dispute_id FOR UPDATE;
 IF disp.status IN ('Resolved','Closed') THEN
  IF disp.resolution_outcome=p_outcome THEN RETURN to_jsonb(disp); END IF;
  RAISE EXCEPTION 'Dispute already resolved';
 END IF;
 IF p_outcome IN ('Refund Buyer','Release to Vendor','Split') THEN
  -- Never add a second settlement to a historical delivered/refunded order.
  IF ord.status IN ('Delivered','Cancelled') OR EXISTS (
   SELECT 1 FROM public.wallet_transactions WHERE reference='refund_order_'||ord.id
    OR reference LIKE 'earning_order_'||ord.id||'_%'
    OR reference LIKE 'dispute_%'||disp.id||'%'
  ) OR EXISTS (SELECT 1 FROM public.disputes WHERE order_id=ord.id AND id<>disp.id
    AND status='Resolved' AND resolution_outcome IN ('Refund Buyer','Release to Vendor','Split')) THEN
   RAISE EXCEPTION 'Order already settled; manual reconciliation required';
  END IF;
  PERFORM id FROM public.profiles WHERE id=ord.customer_id OR id IN (
   SELECT p.vendor_id FROM public.order_items oi JOIN public.products p ON p.id=oi.product_id WHERE oi.order_id=ord.id
  ) ORDER BY id FOR UPDATE;
  IF p_outcome IN ('Refund Buyer','Split') THEN
   portion := CASE WHEN p_outcome='Split' THEN ord.total_kobo/2 ELSE ord.total_kobo END;
   IF portion>0 THEN PERFORM public.wallet_apply(ord.customer_id,portion,'dispute_refund_'||disp.id,'Refund',p_notes); END IF;
  END IF;
  IF p_outcome IN ('Release to Vendor','Split') THEN
   budget := ord.total_kobo - CASE WHEN p_outcome='Split' THEN ord.total_kobo/2 ELSE 0 END;
   SELECT sum(oi.quantity::numeric*oi.unit_price_kobo), count(DISTINCT p.vendor_id)
    INTO total_weight,remaining FROM public.order_items oi JOIN public.products p ON p.id=oi.product_id WHERE oi.order_id=ord.id;
   IF coalesce(total_weight,0)<=0 OR remaining=0 THEN RAISE EXCEPTION 'No vendor associated with order'; END IF;
   FOR item IN SELECT p.vendor_id,sum(oi.quantity::numeric*oi.unit_price_kobo) AS weight
    FROM public.order_items oi JOIN public.products p ON p.id=oi.product_id WHERE oi.order_id=ord.id
    GROUP BY p.vendor_id ORDER BY p.vendor_id LOOP
    portion := CASE WHEN remaining=1 THEN budget-paid ELSE floor(budget*item.weight/total_weight)::bigint END;
    IF portion>0 THEN PERFORM public.wallet_apply(item.vendor_id,portion,'dispute_payout_'||disp.id||'_'||item.vendor_id,'Credit',p_notes); END IF;
    paid:=paid+portion; remaining:=remaining-1;
   END LOOP;
  END IF;
 END IF;
 IF p_outcome IN ('Refund Buyer','Release to Vendor','Split') THEN
  PERFORM set_config('farmers_market.settling_order',ord.id::text,true);
  IF p_outcome='Refund Buyer' THEN
   FOR item IN SELECT product_id,sum(quantity)::bigint AS quantity FROM public.order_items
    WHERE order_id=ord.id GROUP BY product_id ORDER BY product_id LOOP
    UPDATE public.products SET stock=stock+item.quantity WHERE id=item.product_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'Product not found'; END IF;
   END LOOP;
  END IF;
  UPDATE public.orders SET status=CASE WHEN p_outcome='Refund Buyer' THEN 'Cancelled' ELSE 'Delivered' END WHERE id=ord.id;
 END IF;
 UPDATE public.disputes SET status='Resolved' ,resolution_outcome=p_outcome,resolution_notes=p_notes,
  resolved_by=p_actor_id,resolved_at=now(),updated_at=now() WHERE id=disp.id RETURNING * INTO disp;
 INSERT INTO public.dispute_notes(dispute_id,user_id,sender_id,user_role,sender_role,note_text,note)
 VALUES(disp.id,p_actor_id,p_actor_id,'admin','admin','[RESOLVED - Outcome: '||p_outcome||'] '||p_notes,'[RESOLVED - Outcome: '||p_outcome||'] '||p_notes);
 RETURN to_jsonb(disp);
END; $$;
REVOKE ALL ON FUNCTION public.marketplace_resolve_dispute(uuid,uuid,text,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.marketplace_resolve_dispute(uuid,uuid,text,text) TO service_role;
-- Prevent alternate assignment/delivery routes from reopening settled orders or bypassing settlement.
CREATE OR REPLACE FUNCTION public.guard_order_settlement() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF OLD.status IS DISTINCT FROM NEW.status THEN
  IF OLD.status IN ('Delivered','Cancelled') THEN RAISE EXCEPTION 'Invalid order transition'; END IF;
  IF NEW.status IN ('Delivered','Cancelled') AND current_setting('farmers_market.settling_order',true) IS DISTINCT FROM NEW.id::text THEN
   RAISE EXCEPTION 'Use atomic order settlement';
  END IF;
 END IF;
 RETURN NEW;
END; $$;
DROP TRIGGER IF EXISTS guard_order_settlement ON public.orders;
CREATE TRIGGER guard_order_settlement BEFORE UPDATE OF status ON public.orders FOR EACH ROW EXECUTE FUNCTION public.guard_order_settlement();

CREATE OR REPLACE FUNCTION public.marketplace_delivery_proof(
 p_order_id uuid,p_actor_id uuid,p_image_url text,p_recipient_name text,p_notes text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE ord public.orders; result jsonb;
BEGIN
 SELECT * INTO ord FROM public.orders WHERE id=p_order_id FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Order not found'; END IF;
 IF ord.driver_id IS NULL THEN RAISE EXCEPTION 'Access denied'; END IF;
 result:=public.marketplace_transition_order(p_order_id,p_actor_id,'Delivered',NULL);
 PERFORM public.wallet_apply(ord.driver_id,125000,'pod_earning_'||p_order_id,'Credit','Courier delivery payout');
 UPDATE public.orders SET proof_of_delivery_url=p_image_url,pod_recipient_name=p_recipient_name,pod_notes=coalesce(p_notes,'') WHERE id=p_order_id;
 RETURN result;
END; $$;
REVOKE ALL ON FUNCTION public.marketplace_delivery_proof(uuid,uuid,text,text,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.marketplace_delivery_proof(uuid,uuid,text,text,text) TO service_role;
COMMIT;
