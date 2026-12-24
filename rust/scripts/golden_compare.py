#!/usr/bin/env python3
"""Golden comparison: same synthetic fixture -> Python reference vs Rust.

Python side copies app.py/upstream_registry.py/barometer into a temp dir
(so import-time init_db never touches the repo/production DB), seeds a
temp DB from the fixture, freezes the clock, and monkeypatches only the
fetch boundaries (quotes/nav/holdings/type/industry/bk/trends/feeder).
Zero real upstream calls. Rust side runs `fund-valuation-rs golden`.

Usage (from repo root):
  ./venv/bin/python rust/scripts/golden_compare.py
Env: RUST_BIN (default rust/target/release/fund-valuation-rs),
     GOLDEN_FIXTURE (default rust/fixtures/golden.json)
Exit 0 = all fields within tolerance; prints pass/diff list.
"""
import asyncio, copy, datetime, importlib.util, json, os, shutil, sqlite3
import subprocess, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(os.environ.get("GOLDEN_FIXTURE", ROOT / "rust/fixtures/golden.json"))
RUST_BIN = Path(os.environ.get("RUST_BIN", ROOT / "rust/target/release/fund-valuation-rs"))

def load_python_app(tmp: Path):
    for name in ("app.py", "upstream_registry.py"):
        shutil.copy(ROOT / name, tmp / name)
    if (ROOT / "barometer").is_dir():
        shutil.copytree(ROOT / "barometer", tmp / "barometer",
                        ignore=shutil.ignore_patterns("__pycache__"))
    os.environ.update({"FUYAO_API_KEY": "", "OCRSPACE_API_KEY": "",
                       "EMAIL_AUTH": "0", "PREWARM_ENABLED": "0"})
    sys.path.insert(0, str(tmp))
    spec = importlib.util.spec_from_file_location("golden_app", tmp / "app.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)  # init_db() runs against tmp/fund.db
    app.FUYAO_ENABLED = False
    return app

class FrozenDatetime(datetime.datetime):
    epoch = 0
    @classmethod
    def now(cls, tz=None):
        return datetime.datetime.fromtimestamp(cls.epoch, tz)
    @classmethod
    def today(cls):
        return cls.now().date()

def seed_db(app, sc):
    db_path = Path(tempfile.mkdtemp(prefix="golden-db-")) / "fund.db"
    app.DB_PATH = db_path
    app.BACKUP_DIR = db_path.parent / "backups"
    app.init_db()
    now = sc["now_epoch"]
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO users(id,username,password_hash,created_at,"
                 "refresh_seconds) VALUES(1,'golden','x','2026-01-01',?)",
                 (sc.get("refresh_seconds", 60),))
    for i, cat in enumerate(sc.get("categories", [])):
        conn.execute("INSERT INTO user_categories VALUES(1,?,?)", (cat, i))
    for i, f in enumerate(sc["funds"]):
        conn.execute("INSERT INTO user_funds(id,user_id,fund_code,fund_name,"
                     "sort_order,created_at,category) VALUES(?,1,?,?,?,?,?)",
                     (f["id"], f["code"], f["name"], i, "2026-01-01",
                      f.get("category", "")))
        if f.get("ftype"):
            conn.execute("INSERT OR REPLACE INTO fund_type_cache VALUES(?,?,?)",
                         (f["code"], f["ftype"], now))
        for table, key in (("fund_beta", "beta_row"),
                           ("fund_bond_beta", "bond_beta_row")):
            row = f.get(key)
            if row:
                if table == "fund_beta":
                    conn.execute("INSERT OR REPLACE INTO fund_beta VALUES"
                                 "(?,?,?,?,?,?,?)",
                                 (f["code"], row.get("alpha"), row.get("beta"),
                                  row.get("n", 0), row.get("mae_raw"),
                                  row.get("mae_cal"), now))
                else:
                    conn.execute("INSERT OR REPLACE INTO fund_bond_beta VALUES"
                                 "(?,?,?,?,?,?,?,?)",
                                 (f["code"], row.get("alpha"), row.get("beta"),
                                  row.get("n", 0), row.get("mae_raw"),
                                  row.get("mae_cal"), row.get("proxy_code"), now))
        sv = f.get("series") or {}
        for ts, pct in sv.get("own_points", []):
            conn.execute("INSERT OR REPLACE INTO fund_minute_points VALUES(?,?,?)",
                         (f["code"], ts, pct))
        for ts, pct in sv.get("est_history", []):
            conn.execute("INSERT INTO est_history VALUES(?,?,?)",
                         (f["code"], ts, pct))
    for code, tid in (sc.get("stock_themes") or {}).items():
        conn.execute("INSERT OR REPLACE INTO stock_theme VALUES(?,?,0,'manual',?)",
                     (code, tid, now))
    conn.commit(); conn.close()

def run_python(app, sc):
    seed_db(app, sc)
    funds = {f["code"]: f for f in sc["funds"]}
    sym_by_code = {}
    for f in sc["funds"]:
        for h, sym in zip(f["hold"]["holdings"], f.get("syms", [])):
            sym_by_code.setdefault(h["code"], sym)
    FrozenDatetime.epoch = sc["now_epoch"]
    real_dt, real_time = app.datetime, time.time
    app.datetime = FrozenDatetime
    time.time = lambda: float(sc["now_epoch"])  # noqa: E731
    async def singleflight(key, factory):
        return await factory()
    async def fetch_nav(code, name=""):
        return copy.deepcopy(funds[code]["nav"])
    async def fetch_holdings(code):
        return copy.deepcopy(funds[code]["hold"])
    async def fetch_mmap(code):
        return None
    async def holding_symbol(h, mmap):
        return sym_by_code.get(h["code"])
    async def fetch_position(code):
        return funds[code].get("stock_position")
    async def resolve_index(code):
        idx = funds[code].get("feeder_index")
        return copy.deepcopy(idx) if idx else None
    async def fetch_quotes(symbols):
        return {s: copy.deepcopy(sc["quotes"][s]) for s in symbols
                if s in sc["quotes"]}
    async def fetch_industry(code):
        return (sc.get("industries") or {}).get(code)
    async def fetch_bk(bk):
        return copy.deepcopy((sc.get("bk_by_code") or {}).get(bk))
    async def fetch_ftype(code):
        return funds[code].get("ftype")
    async def fetch_holding_trends(code, mmap, date_str, name=None,
                                   market=None, stale_ok=False):
        tr = (sc.get("trends_by_code") or {}).get(code)
        return copy.deepcopy(tr)
    async def fetch_stock_trends(secid, date_str, stale_ok=False):
        tr = (sc.get("index_trends") or {}).get(secid)
        if tr is None:
            # feeder trends fallback values live on the fund fixture
            for f in sc["funds"]:
                idx = f.get("feeder_index") or {}
                if idx.get("secid") == secid and f.get("feeder_trends_chg") is not None:
                    return {"pre_close": 100.0, "points":
                            [[sc["now_epoch"] - 60, 100.0],
                             [sc["now_epoch"], 100.0 + f["feeder_trends_chg"]]]}
        return copy.deepcopy(tr)
    def bond_context(code, fund_name=""):
        f = funds[code]
        return (f.get("bond_name") or f["name"], f.get("bond_benchmark"),
                copy.deepcopy(f.get("bond_holdings") or []))
    patches = {
        "_singleflight": singleflight, "fetch_nav": fetch_nav,
        "fetch_holdings": fetch_holdings,
        "fetch_stock_market_map": fetch_mmap,
        "holding_quote_symbol": holding_symbol,
        "fetch_stock_position": fetch_position,
        "resolve_fund_index": resolve_index, "fetch_quotes": fetch_quotes,
        "quotes_stale": lambda: bool(sc.get("quotes_stale")),
        "fetch_industry": fetch_industry, "_fetch_bk_index": fetch_bk,
        "fetch_fund_type": fetch_ftype,
        "fetch_holding_trends": fetch_holding_trends,
        "fetch_stock_trends": fetch_stock_trends,
        "_bond_context": bond_context, "_ensure_beta": lambda code: None,
    }
    saved = {k: getattr(app, k) for k in patches}
    for k, v in patches.items():
        setattr(app, k, v)
    try:
        async def go():
            est = await app._compute_estimates(1)
            series = await app._compute_series(1)
            return {"estimates": est, "series": series}
        return asyncio.run(go())
    finally:
        for k, v in saved.items():
            setattr(app, k, v)
        app.datetime = real_dt
        time.time = real_time

def diff(py, rs, path, tol, out, counter):
    counter[0] += 1
    if isinstance(py, bool) or isinstance(rs, bool):
        if py is not rs:
            out.append(f"{path}: python={py!r} rust={rs!r}")
        return
    if isinstance(py, (int, float)) and isinstance(rs, (int, float)):
        if abs(py - rs) > tol:
            out.append(f"{path}: python={py!r} rust={rs!r}")
        return
    if type(py) is not type(rs):
        # int/float already handled; None vs value lands here
        if py is None or rs is None or isinstance(py, (dict, list)) != isinstance(rs, (dict, list)):
            out.append(f"{path}: python={py!r} rust={rs!r}")
            return
    if isinstance(py, dict):
        for k in sorted(set(py) | set(rs)):
            if k not in py:
                out.append(f"{path}.{k}: only in rust={rs[k]!r}")
            elif k not in rs:
                out.append(f"{path}.{k}: only in python={py[k]!r}")
            else:
                diff(py[k], rs[k], f"{path}.{k}", tol, out, counter)
    elif isinstance(py, list):
        if len(py) != len(rs):
            out.append(f"{path}: len python={len(py)} rust={len(rs)} "
                       f"python={py!r} rust={rs!r}")
        for i, (a, b) in enumerate(zip(py, rs)):
            diff(a, b, f"{path}[{i}]", tol, out, counter)
    elif py != rs:
        out.append(f"{path}: python={py!r} rust={rs!r}")

def main():
    fixture = json.loads(FIXTURE.read_text())
    tol = fixture.get("tolerance", 1e-9)
    rust = json.loads(subprocess.run(
        [str(RUST_BIN), "golden", str(FIXTURE)],
        capture_output=True, text=True, check=True).stdout)
    tmp = Path(tempfile.mkdtemp(prefix="golden-app-"))
    app = load_python_app(tmp)
    diffs, counter, fund_count = [], [0], 0
    for sc in fixture["scenarios"]:
        fund_count += len(sc["funds"])
        py = run_python(app, sc)
        diff(py, rust[sc["name"]], sc["name"], tol, diffs, counter)
        print(f"scenario {sc['name']}: {len(sc['funds'])} funds compared")
    print(f"golden: {len(fixture['scenarios'])} scenarios, {fund_count} fund cases, "
          f"{counter[0]} fields/nodes compared, tolerance {tol:g}")
    if diffs:
        print(f"DIFFS ({len(diffs)}):")
        for d in diffs:
            print(" ", d)
        return 1
    print("GOLDEN OK: python == rust per fund per field")
    return 0

if __name__ == "__main__":
    sys.exit(main())
