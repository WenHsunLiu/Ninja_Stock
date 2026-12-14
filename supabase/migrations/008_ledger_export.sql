-- 008：帳本自動同步（所有者 2026-12-14 選擇「全自動」）
-- 每日排程以 market_sync 身分「只讀」匯出真實買賣、手續費月退與持股市值，寫入所有者的 Google 帳本。
-- 不開放 market_sync 直接讀帳務表；只能透過下列兩個 SECURITY DEFINER 函式取得固定欄位。
BEGIN;
SET LOCAL lock_timeout = '5s';

-- 持股代號：讓每日行情同步也抓持有中的股票（不在自選清單時也有收盤價可估市值）。
CREATE FUNCTION public.ninja_held_symbols()
RETURNS TABLE(stock_id text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
AS $$
    SELECT h.stock_id::text
    FROM public.holdings AS h
    WHERE (SELECT public.ninja_stock_role()) IN ('market_sync', 'owner')
    ORDER BY 1
$$;
REVOKE ALL ON FUNCTION public.ninja_held_symbols() FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.ninja_held_symbols() TO authenticated;

-- 帳本匯出：買賣（含費稅後的實際收付金額）、月退、持股與最新收盤價。
CREATE FUNCTION public.ninja_ledger_export()
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = ''
AS $$
BEGIN
    IF public.ninja_stock_role() IS DISTINCT FROM 'market_sync'
       AND public.ninja_stock_role() IS DISTINCT FROM 'owner' THEN
        RAISE insufficient_privilege;
    END IF;
    RETURN jsonb_build_object(
        'trades', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'id', t.id, 'date', t.transacted_at, 'action', t.action,
                'stock_id', t.stock_id, 'stock_name', s.stock_name,
                'shares', t.shares, 'price', t.price, 'fee', t.fee, 'tax', t.tax,
                'total_amount', t.total_amount, 'realized_pnl', t.realized_pnl)
                ORDER BY t.transacted_at, t.created_at, t.id)
            FROM public.transactions AS t
            LEFT JOIN public.stocks AS s ON s.stock_id = t.stock_id), '[]'::jsonb),
        'rebates', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'id', r.id, 'date', r.received_at, 'stock_id', r.stock_id,
                'stock_name', s.stock_name, 'amount', r.amount)
                ORDER BY r.received_at, r.created_at, r.id)
            FROM public.fee_rebates AS r
            LEFT JOIN public.stocks AS s ON s.stock_id = r.stock_id), '[]'::jsonb),
        'holdings', coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                'stock_id', h.stock_id, 'stock_name', s.stock_name,
                'shares', h.shares, 'cost_total', h.cost_total,
                'close', q.close, 'close_date', q.date)
                ORDER BY h.stock_id)
            FROM public.holdings AS h
            LEFT JOIN public.stocks AS s ON s.stock_id = h.stock_id
            LEFT JOIN LATERAL (
                SELECT d.close, d.date FROM public.daily_quotes AS d
                WHERE d.stock_id = h.stock_id AND d.close IS NOT NULL
                ORDER BY d.date DESC LIMIT 1) AS q ON TRUE), '[]'::jsonb)
    );
END;
$$;
REVOKE ALL ON FUNCTION public.ninja_ledger_export() FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.ninja_ledger_export() TO authenticated;
COMMIT;
