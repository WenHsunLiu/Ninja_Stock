-- 007：含費加權成本與總成本保存（所有者 2026-12-14 核定 T-01 D1–D9）
-- 未經逐項授權不得套用到正式資料庫。
-- 既有持股以 shares × cost_price 回填 cost_total；舊均價不含買費，回填值同樣不含買費。
-- 若正式帳本已有交易，套用前須先出逐筆重算對照（T-01 D9）。
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.holdings ADD COLUMN cost_total numeric(18,4);
UPDATE public.holdings SET cost_total = round(shares * cost_price, 4);
ALTER TABLE public.holdings
    ALTER COLUMN cost_total SET NOT NULL,
    ADD CONSTRAINT holdings_cost_total_nonnegative CHECK (cost_total >= 0),
    ALTER COLUMN cost_price TYPE numeric(14,4);

ALTER TABLE public.transactions
    ALTER COLUMN realized_pnl TYPE numeric(16,4),
    ADD COLUMN cost_removed numeric(18,4),
    ADD COLUMN fee_source text CHECK (fee_source IN ('estimated','actual'));

-- 舊簽名移除：未更新的應用程式在寫入前就會失敗，不會寫入不含費的成本。
DROP FUNCTION public.ninja_record_trade(
    uuid, text, text, date, numeric, integer, numeric, text,
    integer, numeric, numeric, numeric, numeric, numeric, numeric, numeric, numeric);

CREATE FUNCTION public.ninja_record_trade(
    p_request_id uuid, p_stock_id text, p_action text, p_date date,
    p_price numeric, p_shares integer, p_discount numeric, p_notes text,
    p_expected_shares integer, p_expected_cost_total numeric,
    p_cost_total numeric, p_cost numeric, p_cost_removed numeric,
    p_fee numeric, p_tax numeric, p_total numeric, p_fee_source text,
    p_pnl numeric, p_roi numeric, p_stop numeric
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = ''
AS $$
DECLARE
    position public.holdings%ROWTYPE;
    entry public.transactions%ROWTYPE;
    payload jsonb := jsonb_build_array(p_stock_id, p_action, p_date, p_price, p_shares,
                                       p_discount, p_notes, p_fee, p_tax, p_fee_source);
    remaining integer;
BEGIN
    IF public.ninja_stock_role() IS DISTINCT FROM 'owner' THEN
        RAISE insufficient_privilege;
    END IF;
    IF p_request_id IS NULL OR p_action IS NULL OR p_action NOT IN ('BUY','SELL')
        OR p_price IS NULL OR p_price <= 0 OR p_shares IS NULL OR p_shares <= 0
        OR p_fee IS NULL OR p_fee < 0 OR p_tax IS NULL OR p_tax < 0
        OR p_cost_total IS NULL OR p_cost_total < 0
        OR p_fee_source IS NULL OR p_fee_source NOT IN ('estimated','actual') THEN
        RAISE EXCEPTION USING ERRCODE = 'NS004', MESSAGE = 'invalid trade';
    END IF;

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
        -- Python 依這個精確部位（股數＋總成本）計價；部位不同就要求重算。
        IF coalesce(position.shares, 0) IS DISTINCT FROM p_expected_shares OR
           position.cost_total IS DISTINCT FROM p_expected_cost_total THEN
            RETURN jsonb_build_object('status','requote','shares',position.shares,
                                      'cost_total',position.cost_total);
        END IF;
        -- 帳務恆等式：買入成本增加額 = 總支出；賣出移出成本 = 舊成本 − 新成本，出清歸零。
        IF p_action = 'BUY' AND
           p_cost_total IS DISTINCT FROM coalesce(position.cost_total, 0) + p_total THEN
            RAISE EXCEPTION USING ERRCODE = 'NS004', MESSAGE = 'cost does not include buy outlay';
        END IF;
        IF p_action = 'SELL' AND (
           p_cost_total IS DISTINCT FROM position.cost_total - p_cost_removed
           OR (p_shares = position.shares AND p_cost_total <> 0)
           OR p_pnl IS DISTINCT FROM p_total - p_cost_removed) THEN
            RAISE EXCEPTION USING ERRCODE = 'NS004', MESSAGE = 'cost removal mismatch';
        END IF;

        INSERT INTO public.transactions
            (request_id, request_payload, stock_id, action, transacted_at, price, shares,
             fee, tax, total_amount, realized_pnl, realized_roi, cost_removed, fee_source, notes)
        VALUES (p_request_id, payload, p_stock_id, p_action, p_date, p_price, p_shares,
                p_fee, p_tax, p_total,
                CASE WHEN p_action = 'SELL' THEN p_pnl ELSE 0 END,
                CASE WHEN p_action = 'SELL' THEN p_roi ELSE 0 END,
                CASE WHEN p_action = 'SELL' THEN p_cost_removed END,
                p_fee_source, p_notes) RETURNING * INTO entry;
        IF p_action = 'BUY' THEN
            IF position.id IS NULL THEN
                INSERT INTO public.holdings (stock_id, shares, cost_price, cost_total, stop_loss_price, notes)
                VALUES (p_stock_id, p_shares, p_cost, p_cost_total, p_stop, p_notes);
            ELSE
                UPDATE public.holdings SET shares = position.shares + p_shares, cost_price = p_cost,
                    cost_total = p_cost_total, updated_at = now() WHERE id = position.id;
            END IF;
        ELSE
            remaining := position.shares - p_shares;
            IF remaining = 0 THEN
                DELETE FROM public.holdings WHERE id = position.id;
            ELSE
                UPDATE public.holdings SET shares = remaining, cost_price = p_cost,
                    cost_total = p_cost_total, updated_at = now() WHERE id = position.id;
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
-- 手續費月退（所有者 2026-12-14 核定：沖減成本）。
-- 持有中：沖減該股剩餘總成本；已出清：計入已實現損益。
CREATE TABLE public.fee_rebates (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id uuid UNIQUE NOT NULL,
    request_payload jsonb NOT NULL,
    stock_id varchar(10) NOT NULL REFERENCES public.stocks(stock_id) ON DELETE CASCADE,
    received_at date NOT NULL,
    amount numeric(12,2) NOT NULL CHECK (amount > 0),
    applied_to text NOT NULL CHECK (applied_to IN ('cost','realized')),
    cost_total_before numeric(18,4),
    cost_total_after numeric(18,4),
    notes text,
    created_at timestamptz DEFAULT timezone('utc', now())
);
ALTER TABLE public.fee_rebates ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.fee_rebates FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON public.fee_rebates TO authenticated;
CREATE POLICY owner_read ON public.fee_rebates FOR SELECT TO authenticated
    USING ((SELECT public.ninja_stock_role()) = 'owner');

CREATE FUNCTION public.ninja_record_fee_rebate(
    p_request_id uuid, p_stock_id text, p_date date, p_amount numeric, p_notes text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = ''
AS $$
DECLARE
    position public.holdings%ROWTYPE;
    entry public.fee_rebates%ROWTYPE;
    payload jsonb := jsonb_build_array(p_stock_id, p_date, p_amount, p_notes);
BEGIN
    IF public.ninja_stock_role() IS DISTINCT FROM 'owner' THEN
        RAISE insufficient_privilege;
    END IF;
    IF p_request_id IS NULL OR p_stock_id IS NULL OR p_date IS NULL
        OR p_amount IS NULL OR p_amount <= 0 OR p_amount <> round(p_amount, 2) THEN
        RAISE EXCEPTION USING ERRCODE = 'NS004', MESSAGE = 'invalid rebate';
    END IF;
    PERFORM pg_advisory_xact_lock(8061, hashtext(p_request_id::text));
    SELECT * INTO entry FROM public.fee_rebates WHERE request_id = p_request_id;
    IF FOUND THEN
        IF entry.request_payload IS DISTINCT FROM payload THEN
            RAISE EXCEPTION USING ERRCODE = 'NS003', MESSAGE = 'request payload changed';
        END IF;
    ELSE
        PERFORM pg_advisory_xact_lock(8062, hashtext(p_stock_id));
        SELECT * INTO position FROM public.holdings WHERE stock_id = p_stock_id FOR UPDATE;
        IF position.id IS NOT NULL THEN
            IF p_amount >= position.cost_total THEN
                RAISE EXCEPTION USING ERRCODE = 'NS004', MESSAGE = 'rebate exceeds cost';
            END IF;
            UPDATE public.holdings SET cost_total = position.cost_total - p_amount,
                cost_price = round((position.cost_total - p_amount) / position.shares, 4),
                updated_at = now() WHERE id = position.id;
            INSERT INTO public.fee_rebates (request_id, request_payload, stock_id, received_at, amount,
                applied_to, cost_total_before, cost_total_after, notes)
            VALUES (p_request_id, payload, p_stock_id, p_date, p_amount, 'cost',
                position.cost_total, position.cost_total - p_amount, p_notes) RETURNING * INTO entry;
        ELSE
            INSERT INTO public.fee_rebates (request_id, request_payload, stock_id, received_at, amount,
                applied_to, notes)
            VALUES (p_request_id, payload, p_stock_id, p_date, p_amount, 'realized', p_notes)
            RETURNING * INTO entry;
        END IF;
    END IF;
    RETURN jsonb_build_object('status','success','stock_id',entry.stock_id,
        'applied_to',entry.applied_to,'amount',entry.amount);
END;
$$;
REVOKE ALL ON FUNCTION public.ninja_record_fee_rebate FROM PUBLIC, anon, service_role;
GRANT EXECUTE ON FUNCTION public.ninja_record_fee_rebate TO authenticated;
COMMIT;
