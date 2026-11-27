BEGIN;
SET LOCAL lock_timeout = '5s';

-- Historical entries have no submission ID; no backfill or ledger replay is needed.
ALTER TABLE public.transactions ADD COLUMN request_id uuid UNIQUE,
                               ADD COLUMN request_payload jsonb;

CREATE FUNCTION public.ninja_record_trade(
    p_request_id uuid, p_stock_id text, p_action text, p_date date,
    p_price numeric, p_shares integer, p_discount numeric, p_notes text,
    p_expected_shares integer, p_expected_cost numeric, p_cost numeric,
    p_fee numeric, p_tax numeric, p_total numeric, p_pnl numeric, p_roi numeric,
    p_stop numeric
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = ''
AS $$
DECLARE
    position public.holdings%ROWTYPE;
    entry public.transactions%ROWTYPE;
    payload jsonb := jsonb_build_array(p_stock_id, p_action, p_date, p_price, p_shares, p_discount, p_notes);
    remaining integer;
BEGIN
    IF public.ninja_stock_role() IS DISTINCT FROM 'owner' THEN
        RAISE insufficient_privilege;
    END IF;
    IF p_request_id IS NULL OR p_action IS NULL OR p_action NOT IN ('BUY','SELL')
        OR p_price IS NULL OR p_price <= 0 OR p_shares IS NULL OR p_shares <= 0 THEN
        RAISE EXCEPTION USING ERRCODE = 'NS004', MESSAGE = 'invalid trade';
    END IF;

    -- Separate lock namespaces. Even the first buy and a fully closed position serialize.
    PERFORM pg_advisory_xact_lock(8061, hashtext(p_request_id::text));
    SELECT * INTO entry FROM public.transactions WHERE request_id = p_request_id;
    IF FOUND THEN
        IF entry.request_payload IS DISTINCT FROM payload THEN
            RAISE EXCEPTION USING ERRCODE = 'NS003', MESSAGE = 'request payload changed';
        END IF;
    ELSE
        PERFORM pg_advisory_xact_lock(8062, hashtext(p_stock_id));
        SELECT * INTO position FROM public.holdings WHERE stock_id = p_stock_id FOR UPDATE;
        IF p_action = 'SELL' AND position.id IS NULL THEN
            RAISE EXCEPTION USING ERRCODE = 'NS001', MESSAGE = 'no holding';
        END IF;
        IF p_action = 'SELL' AND p_shares > position.shares THEN
            RAISE EXCEPTION USING ERRCODE = 'NS002', MESSAGE = 'insufficient shares';
        END IF;
        -- Apply Python's existing price/fee rounding only to the exact position it priced.
        IF coalesce(position.shares, 0) IS DISTINCT FROM p_expected_shares OR
           position.cost_price IS DISTINCT FROM p_expected_cost THEN
            RETURN jsonb_build_object('status','requote','shares',position.shares,'cost',position.cost_price);
        END IF;

        INSERT INTO public.transactions
            (request_id, request_payload, stock_id, action, transacted_at, price, shares,
             fee, tax, total_amount, realized_pnl, realized_roi, notes)
        VALUES (p_request_id, payload, p_stock_id, p_action, p_date, p_price, p_shares,
                p_fee, p_tax, p_total, p_pnl, p_roi, p_notes) RETURNING * INTO entry;
        IF p_action = 'BUY' THEN
            IF position.id IS NULL THEN
                INSERT INTO public.holdings (stock_id, shares, cost_price, stop_loss_price, notes)
                VALUES (p_stock_id, p_shares, p_cost, p_stop, p_notes);
            ELSE
                UPDATE public.holdings SET shares = position.shares + p_shares, cost_price = p_cost,
                    updated_at = now() WHERE id = position.id;
            END IF;
        ELSE
            remaining := position.shares - p_shares;
            IF remaining = 0 THEN
                DELETE FROM public.holdings WHERE id = position.id;
            ELSE
                UPDATE public.holdings SET shares = remaining, updated_at = now() WHERE id = position.id;
            END IF;
        END IF;
    END IF;
    RETURN jsonb_build_object('status','success','stock_id',entry.stock_id,'action',entry.action)
        || CASE WHEN entry.action = 'SELL' THEN jsonb_build_object(
            'realized_pnl',entry.realized_pnl,'realized_roi',entry.realized_roi) ELSE '{}'::jsonb END;
END;
$$;

REVOKE ALL ON FUNCTION public.ninja_record_trade FROM PUBLIC, anon, service_role;
GRANT EXECUTE ON FUNCTION public.ninja_record_trade TO authenticated;
-- A stale application must fail before writing its first half of a trade.
REVOKE INSERT, UPDATE, DELETE ON public.transactions, public.holdings FROM authenticated;
COMMIT;
