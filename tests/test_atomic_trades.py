"""Run against a disposable local cluster. Put initdb, pg_ctl and psql on PATH."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

from postgrest.exceptions import APIError
import pytest

from src.services.portfolio_service import PortfolioService, TradeValidationError

OWNER = "73000000-0000-0000-0000-000000000001"
SYNC = "73000000-0000-0000-0000-000000000002"
SQL = Path(__file__).resolve().parents[1] / "supabase"


@pytest.fixture(scope="module")
def database():
    if not all(shutil.which(cmd) for cmd in ("initdb", "pg_ctl", "psql")):
        pytest.skip("local PostgreSQL binaries required")
    with tempfile.TemporaryDirectory(prefix="ns08-", dir="/tmp") as folder:
        data = str(Path(folder) / "data")
        env = {"PATH": os.environ["PATH"], "LC_ALL": "C", "PGHOST": folder,
               "PGUSER": "postgres", "PGDATABASE": "postgres"}
        def run(args, **kwargs):
            try:
                return subprocess.run(args, env=env, capture_output=True, text=True, check=True, timeout=60, **kwargs)
            except subprocess.CalledProcessError as exc:
                if hasattr(exc, "add_note"):
                    exc.add_note(exc.stderr)
                raise

        def sql(stmt, *variables):
            return run(["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose",
                        *variables], input=stmt).stdout.strip()

        run(["initdb", "-D", data, "-U", "postgres", "--auth=trust", "--encoding=UTF8"])
        run(["pg_ctl", "-D", data, "-l", str(Path(folder) / "log"),
             "-o", f"-k {folder} -c listen_addresses='' -c unix_socket_permissions=0700", "-w", "start"])
        try:
            sql("""CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role;
                CREATE SCHEMA auth; CREATE TABLE auth.users(id uuid PRIMARY KEY, email text);
                CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$
                  SELECT (current_setting('request.jwt.claims',true)::jsonb->>'sub')::uuid $$;""")
            for migration in sorted((SQL / "migrations").glob("*.sql")):
                if migration.name.startswith("006"):
                    sql((SQL / "tests/application_access.sql").read_text())
                    sql("""INSERT INTO stocks(stock_id, stock_name, market_type) VALUES ('OLD','舊資料','twse');
                           INSERT INTO transactions(stock_id,action,transacted_at,price,shares,total_amount)
                           VALUES ('OLD','BUY','2026-01-01',100,1,120);""")
                sql(migration.read_text())
            assert sql("SELECT count(*) FROM transactions WHERE stock_id='OLD' AND request_id IS NULL") == "1"
            sql(f"""INSERT INTO auth.users VALUES ('{OWNER}','owner@local'),('{SYNC}','sync@local');
                INSERT INTO ninja_stock_private.account_roles VALUES ('{OWNER}','owner'),('{SYNC}','market_sync');""")
            # Only armed symbols pause after their ledger insert. The first writer
            # holds the genuine RPC lock until PostgreSQL reports the waiting peer.
            sql("""CREATE TABLE race_probe (
                     stock_id text PRIMARY KEY, namespace oid NOT NULL,
                     writer integer, waiter integer, lock_key oid);
                   CREATE FUNCTION observe_trade_wait() RETURNS trigger LANGUAGE plpgsql AS $$
                   DECLARE
                     ns oid;
                     expected_key oid;
                     waiting_pid integer;
                     deadline timestamptz := clock_timestamp() + interval '8 seconds';
                   BEGIN
                     SELECT namespace INTO ns FROM public.race_probe
                      WHERE stock_id = NEW.stock_id AND writer IS NULL;
                     IF NOT FOUND THEN RETURN NEW; END IF;
                     expected_key := hashtext(CASE WHEN ns = 8061 THEN NEW.request_id::text
                                                   ELSE NEW.stock_id END)::oid;
                     LOOP
                       SELECT pid INTO waiting_pid FROM pg_locks
                        WHERE locktype = 'advisory' AND NOT granted AND classid = ns
                          AND objid = expected_key AND objsubid = 2
                          AND pg_backend_pid() = ANY(pg_blocking_pids(pid));
                       EXIT WHEN waiting_pid IS NOT NULL;
                       IF clock_timestamp() >= deadline THEN
                         RAISE EXCEPTION 'No competing backend on expected trade lock';
                       END IF;
                       PERFORM pg_sleep(0.01);
                     END LOOP;
                     UPDATE public.race_probe SET writer = pg_backend_pid(), waiter = waiting_pid,
                            lock_key = expected_key WHERE stock_id = NEW.stock_id;
                     RETURN NEW;
                   END; $$;
                   CREATE TRIGGER observe_wait AFTER INSERT ON transactions
                     FOR EACH ROW EXECUTE FUNCTION observe_trade_wait();""")
            yield sql
        finally:
            run(["pg_ctl", "-D", data, "-m", "fast", "-w", "stop"])


class SqlClient:
    """Execute the same named RPC parameters as PostgREST, on a new connection per call."""
    def __init__(self, database, user=OWNER):
        self.sql = database
        self.user = user

    def rpc(self, name, params):
        def execute():
            variables, args = [], []
            for key, value in params.items():
                if value is None:
                    args.append(f"{key} => NULL")
                else:
                    variables.extend(["-v", f"{key}={value}"])
                    args.append(f"{key} => :'{key}'")
            statement = (f"SET ROLE authenticated; SET request.jwt.claims = '{json.dumps({'sub': self.user})}';"
                         f"SELECT public.{name}({', '.join(args)});")
            try:
                return SimpleNamespace(data=json.loads(self.sql(statement, *variables)))
            except subprocess.CalledProcessError as exc:
                match = re.search(r"ERROR:\s+([A-Z0-9]{5}):", exc.stderr)
                if not match:
                    raise
                raise APIError({"code": match[1], "message": "database error", "details": "", "hint": ""}) from exc
        return SimpleNamespace(execute=execute)


def stock(database, symbol):
    database("INSERT INTO stocks(stock_id, stock_name, market_type) VALUES (:'s', :'s','twse')", "-v", f"s={symbol}")
    return PortfolioService(client=SqlClient(database))


def race(database, symbol, namespace, first, second):
    database("INSERT INTO race_probe(stock_id, namespace) VALUES (:'s', :'ns')",
             "-v", f"s={symbol}", "-v", f"ns={namespace}")
    barrier = Barrier(2)
    def worker(call):
        barrier.wait(timeout=5)
        return call()
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(worker, call) for call in (first, second)]
        results = [p.result(timeout=15) for p in pending]
    evidence = json.loads(database(
        "SELECT row_to_json(p) FROM public.race_probe p WHERE stock_id = :'s'", "-v", f"s={symbol}"))
    assert evidence["writer"] and evidence["waiter"] and evidence["writer"] != evidence["waiter"]
    print("Observed PostgreSQL advisory lock:", json.dumps(evidence))
    return results


@pytest.mark.parametrize("trial", range(1, 4))
def test_replay_concurrent_buy_and_changed_payload(database, trial):
    symbol = f"RETRY{trial}"
    svc = stock(database, symbol)
    key = str(uuid4())

    def buy():
        return svc.record_buy(symbol, "2026-01-02", 100, 100, request_id=key)

    left, right = race(database, symbol, 8061, buy, buy)
    assert left == right == buy() == {"status": "success", "stock_id": symbol, "action": "BUY"}
    with pytest.raises(TradeValidationError, match="其他內容"):
        svc.record_buy(symbol, "2026-01-02", 100, 101, request_id=key)
    assert database("SELECT shares,cost_price FROM holdings WHERE stock_id=:'s'",
                    "-v", f"s={symbol}") == "100|100.00"
    assert database("SELECT request_id,shares,fee,total_amount FROM transactions WHERE stock_id=:'s'",
                    "-v", f"s={symbol}") == f"{key}|100|20.00|10020.00"


def test_mid_write_failure_rolls_back_and_same_request_recovers(database):
    svc = stock(database, "FAULT")
    database("""CREATE FUNCTION fail_holding() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'synthetic failure'; END; $$;
        CREATE TRIGGER injected BEFORE INSERT OR UPDATE OR DELETE ON holdings
        FOR EACH ROW EXECUTE FUNCTION fail_holding();""")
    key = str(uuid4())
    try:
        with pytest.raises(APIError) as failure:
            svc.record_buy("FAULT", "2026-01-02", 100, 5, request_id=key)
        assert failure.value.code == "P0001"
        for table in ("holdings", "transactions"):
            assert database(f"SELECT count(*) FROM {table} WHERE stock_id='FAULT'") == "0"
    finally:
        database("DROP TRIGGER injected ON holdings")
    assert svc.record_buy("FAULT", "2026-01-02", 100, 5, request_id=key)["status"] == "success"


@pytest.mark.parametrize("target", ["transactions", "holdings"])
def test_failed_sale_preserves_existing_ledger_and_position(database, target):
    symbol = "FAULT_TX" if target == "transactions" else "FAULT_H"
    svc = stock(database, symbol)
    svc.record_buy(symbol, "2026-01-01", 100, 10)
    ledger = "SELECT row_to_json(t) FROM transactions t WHERE stock_id=:'s' ORDER BY id"
    position = "SELECT row_to_json(h) FROM holdings h WHERE stock_id=:'s'"
    args = ("-v", f"s={symbol}")
    before = [database(stmt, *args) for stmt in (ledger, position)]
    database(f"""CREATE OR REPLACE FUNCTION fail_write() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'synthetic failure'; END; $$;
        CREATE TRIGGER injected AFTER INSERT OR UPDATE OR DELETE ON {target}
        FOR EACH ROW EXECUTE FUNCTION fail_write();""")
    key = str(uuid4())
    def sell():
        return svc.record_sell(symbol, "2026-01-02", 110, 5, request_id=key)
    try:
        with pytest.raises(APIError) as failure:
            sell()
        assert failure.value.code == "P0001"
        assert [database(stmt, *args) for stmt in (ledger, position)] == before
    finally:
        database(f"DROP TRIGGER injected ON {target}")
    assert sell() == sell()
    assert database("SELECT shares FROM holdings WHERE stock_id=:'s'", *args) == "5"
    assert database("SELECT count(*) FROM transactions WHERE request_id=:'k'", "-v", f"k={key}") == "1"


@pytest.mark.parametrize("trial", range(1, 4))
def test_concurrent_sells_and_full_exit_replay(database, trial):
    symbol = f"SELL{trial}"
    svc = stock(database, symbol)
    svc.record_buy(symbol, "2026-01-01", 100, 100)
    first, second = str(uuid4()), str(uuid4())

    def sell(key):
        try:
            result = svc.record_sell(symbol, "2026-01-02", 110, 80, request_id=key)
        except TradeValidationError as exc:
            assert "超過" in str(exc)
            return None
        assert result["status"] == "success"
        assert (result["realized_pnl"], result["realized_roi"]) == (754, 9.43)
        return key

    outcomes = race(database, symbol, 8062, lambda: sell(first), lambda: sell(second))
    assert outcomes.count(None) == 1
    winner = next(key for key in outcomes if key is not None)
    args = ("-v", f"s={symbol}")
    assert database("SELECT shares,cost_price FROM holdings WHERE stock_id=:'s'", *args) == "20|100.00"
    assert database("""SELECT request_id,shares,fee,tax,total_amount,realized_pnl,realized_roi
                        FROM transactions WHERE stock_id=:'s' AND action='SELL'""",
                    *args) == f"{winner}|80|20.00|26.00|8754.00|754.00|9.43"
    key = str(uuid4())
    def close():
        return svc.record_sell(symbol, "2026-01-03", 110, 20, request_id=key)
    assert close() == close()
    assert database("SELECT count(*) FROM holdings WHERE stock_id=:'s'", *args) == "0"
    assert database("SELECT count(*) FROM transactions WHERE stock_id=:'s'", *args) == "3"


@pytest.mark.parametrize("trial", range(1, 4))
def test_parallel_buys_preserve_both_updates_and_cost(database, trial):
    symbol = f"BOTH{trial}"
    svc = stock(database, symbol)
    def buy(price):
        return svc.record_buy(symbol, "2026-01-02", price, 5)
    results = race(database, symbol, 8062, lambda: buy(100), lambda: buy(105))
    assert [result["status"] for result in results] == ["success", "success"]
    args = ("-v", f"s={symbol}")
    assert database("SELECT shares,cost_price FROM holdings WHERE stock_id=:'s'", *args) == "10|102.50"
    assert database("""SELECT action,price,shares,fee,tax,total_amount FROM transactions
                        WHERE stock_id=:'s' ORDER BY price""", *args).splitlines() == [
        "BUY|100.00|5|20.00|0.00|520.00", "BUY|105.00|5|20.00|0.00|545.00"]


def test_private_access_and_direct_write_permissions(database):
    owner = stock(database, "AUTH")
    owner.record_buy("AUTH", "2026-01-01", 100, 1)
    ledger_view = """SET ROLE authenticated;
                     SELECT set_config('request.jwt.claims', :'claims', false);
                     SELECT (SELECT count(*) FROM holdings WHERE stock_id='AUTH'),
                            (SELECT count(*) FROM transactions WHERE stock_id='AUTH');"""
    def visible(user):
        claims = json.dumps({"sub": user})
        return database(ledger_view, "-v", f"claims={claims}").splitlines()[-1]

    assert visible(OWNER) == "1|1"
    for user in (SYNC, str(uuid4())):
        assert visible(user) == "0|0"
        svc = PortfolioService(client=SqlClient(database, user))
        with pytest.raises(APIError) as failure:
            svc.record_buy("AUTH", "2026-01-01", 100, 1)
        assert failure.value.code == "42501"
    assert database("""SELECT bool_and(NOT has_function_privilege(r, p.oid, 'EXECUTE'))
        FROM pg_proc p CROSS JOIN unnest(ARRAY['anon','service_role']) r
        WHERE p.proname='ninja_record_trade'""") == "t"
    assert database("""SELECT bool_and(NOT has_table_privilege('authenticated', t, perm))
        FROM unnest(ARRAY['public.holdings','public.transactions']) t
        CROSS JOIN unnest(ARRAY['INSERT','UPDATE','DELETE']) perm""") == "t"
