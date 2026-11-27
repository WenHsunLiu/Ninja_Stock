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


def race(first, second):
    barrier = Barrier(2)
    def worker(call):
        barrier.wait(timeout=5)
        return call()
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(worker, call) for call in (first, second)]
        return [p.result(timeout=15) for p in pending]


def test_replay_concurrent_buy_and_changed_payload(database):
    svc = stock(database, "RETRY")
    key = str(uuid4())
    def buy():
        return svc.record_buy("RETRY", "2026-01-02", 100, 100, request_id=key)
    left, right = race(buy, buy)
    assert left == right == buy()
    assert database("SELECT shares FROM holdings WHERE stock_id='RETRY'") == "100"
    assert database("SELECT count(*) FROM transactions WHERE stock_id='RETRY'") == "1"
    with pytest.raises(TradeValidationError, match="其他內容"):
        svc.record_buy("RETRY", "2026-01-02", 100, 101, request_id=key)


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


def test_concurrent_sells_and_full_exit_replay(database):
    svc = stock(database, "SELL")
    svc.record_buy("SELL", "2026-01-01", 100, 100)
    def sell():
        try:
            return svc.record_sell("SELL", "2026-01-02", 110, 80)["status"]
        except TradeValidationError as exc:
            assert "超過" in str(exc)
            return "rejected"
    assert sorted(race(sell, sell)) == ["rejected", "success"]
    assert database("SELECT shares FROM holdings WHERE stock_id='SELL'") == "20"
    assert database("SELECT count(*) FROM transactions WHERE stock_id='SELL' AND action='SELL'") == "1"
    key = str(uuid4())
    def close():
        return svc.record_sell("SELL", "2026-01-03", 110, 20, request_id=key)
    assert close() == close()
    assert database("SELECT count(*) FROM holdings WHERE stock_id='SELL'") == "0"


def test_parallel_buys_preserve_both_updates_and_cost(database):
    svc = stock(database, "BOTH")
    def buy(price):
        return svc.record_buy("BOTH", "2026-01-02", price, 5)
    race(lambda: buy(100), lambda: buy(105))
    assert database("SELECT shares,cost_price FROM holdings WHERE stock_id='BOTH'") == "10|102.50"


def test_private_access_and_direct_write_permissions(database):
    stock(database, "AUTH")
    for user in (SYNC, str(uuid4())):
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
