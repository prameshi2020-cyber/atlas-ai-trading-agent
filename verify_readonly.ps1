# READ-ONLY verification of the 5 requested items. Writes nothing to the repository or database.
# Run from the project's activated virtual environment:
#   powershell -ExecutionPolicy Bypass -File .\verify_readonly.ps1
# Redact anything you consider sensitive (e.g. process command lines) before pasting the output.
$ErrorActionPreference = 'Continue'
Set-Location E:\ATLAS                      # .env is looked up relative to the working directory
$env:PYTHONDONTWRITEBYTECODE = '1'         # no .pyc files
$expectedBranch = 'feature/paper-trading-engine'
$expectedHead   = 'f0982baff6ca4b28b58d883ccd0e5366f18840b7'

# ---- items 1, 2, 3 (Python; database opened with mode=ro; .env values are never printed) ----
$py = @'
"""READ-ONLY verification of items 1-3. Run from the repository root:  python -B -   (script on stdin)
Writes nothing, never connects to an exchange, opens the database with mode=ro, never prints .env values."""
import ast, datetime as dt, os, pathlib, re, sqlite3, sys

sys.dont_write_bytecode = True
ROOT = pathlib.Path.cwd().resolve()
sys.path.insert(0, str(ROOT))

def section(title): print(f"\n=== {title}")

def arg_defaults(fn):
    a = fn.args; pos = a.posonlyargs + a.args; out = {}
    for arg, d in zip(pos[len(pos) - len(a.defaults):], a.defaults): out[arg.arg] = ast.unparse(d)
    for arg, d in zip(a.kwonlyargs, a.kw_defaults):
        if d is not None: out[arg.arg] = ast.unparse(d)
    return out

def parse(rel):
    p = ROOT / rel
    if not p.is_file(): print(f"{rel}: NOT FOUND"); return None, None
    src = p.read_text(encoding="utf-8", errors="replace"); return src, ast.parse(src)

def show_calls(rel, names):
    src, tree = parse(rel)
    if tree is None: return
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func; nm = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
            if nm in names:
                print(f"  {rel}:{node.lineno}: " + re.sub(r"\s+", " ", ast.get_source_segment(src, node) or "")[:190])

def show_defaults(rel, func, cls=None):
    src, tree = parse(rel)
    if tree is None: return
    scope = tree
    if cls:
        scope = next((n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == cls), None)
        if scope is None: print(f"  {rel}: class {cls} not found"); return
    for n in ast.walk(scope):
        if isinstance(n, ast.FunctionDef) and n.name == func:
            print(f"  {rel}:{n.lineno} {(cls + '.') if cls else ''}{func} defaults: {arg_defaults(n)}"); return
    print(f"  {rel}: {func} not found")

# ---------------------------------------------------------------- 1
section("1. Effective defer_execution (final boolean + source only; no .env values)")
s = None
try:
    import app.config.settings as sm
    s = sm.settings
    backend = "pydantic-settings" if any(c.__name__ == "BaseSettings" for c in type(s).__mro__) \
              else "fallback loader (reads process env only; ignores .env)"
    env_set = any(k.upper() == "DEFER_EXECUTION" for k in os.environ)
    keys, envfile = set(), ROOT / ".env"
    if envfile.is_file():
        for line in envfile.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            if m and not line.lstrip().startswith("#"): keys.add(m.group(1).upper())
    in_dotenv = "DEFER_EXECUTION" in keys
    if env_set: source = "process environment variable"
    elif in_dotenv and backend == "pydantic-settings": source = ".env file"
    elif in_dotenv: source = "NONE effective (.env defines the key but the fallback loader ignores it)"
    else: source = "code default (no override)"
    print("effective defer_execution :", s.defer_execution)
    print("source of the value       :", source)
    print("settings loader in use    :", backend)
    print("DEFAULT_DEFER_EXECUTION   :", getattr(sm, "DEFAULT_DEFER_EXECUTION", "n/a"))
    print(".env present              :", envfile.is_file(), "(looked up relative to:", ROOT, ")")
except Exception as exc:
    print("CANNOT BE DETERMINED:", type(exc).__name__, "-", exc)

# ---------------------------------------------------------------- 2
section("2. Configured symbols and effective risk limits")
if s is not None:
    print("symbols                   :", list(s.symbols))
    print("environment / poll (s)    :", s.environment, "/", s.market_poll_interval_seconds)
    fields = list(getattr(type(s), "model_fields", {}).keys()) or list(vars(s).keys())
    print("settings fields (names)   :", fields)
    print("  -> any risk/fee/sizing field settable via settings/.env:",
          [f for f in fields if re.search(r"risk|fee|position|drawdown|loss|cash", f, re.I)] or "NONE")
try:
    from app.risk.models import RiskConfig
    rc = RiskConfig()
    print("RiskConfig() defaults     : risk_per_trade=%s | maximum_position_pct=%s | max_concurrent_positions=%s | "
          "daily_loss_limit_pct=%s | max_drawdown_pct=%s | minimum_position_size=%s" % (
          rc.risk_per_trade, rc.maximum_position_pct, rc.max_concurrent_positions,
          rc.daily_loss_limit_pct, rc.max_drawdown_pct, rc.minimum_position_size))
except Exception as exc:
    print("RiskConfig CANNOT BE DETERMINED:", type(exc).__name__, "-", exc)
print("how the app builds the engine (static read of source, nothing executed):")
show_defaults("app/trading/bootstrap.py", "create_paper_trading_engine")
show_defaults("app/trading/broker.py", "__init__", cls="PaperBroker")
show_calls("app/trading/bootstrap.py", {"PaperBroker", "RiskConfig", "RiskManager"})
show_calls("app/main.py", {"create_paper_trading_engine", "PaperTradingRunner", "StopPolicy", "StrategyEngine"})

# ---------------------------------------------------------------- 3
section("3. Latest stored candle per configured symbol (database opened mode=ro)")
try:
    from app.database import connection
    db = pathlib.Path(connection.DATABASE_PATH).resolve()
    print("database file             :", db, "| exists:", db.is_file(), "| size bytes:", db.stat().st_size if db.is_file() else "n/a")
    if not db.is_file(): raise FileNotFoundError("database file not found; nothing opened")
    con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5)
    now = dt.datetime.now(dt.timezone.utc)
    print("current UTC time          :", now.isoformat(timespec="seconds"))
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "market_candles" not in tables: print("market_candles table is ABSENT")
    else:
        def fmt(sec):
            sign = "-" if sec < 0 else ""; sec = abs(int(sec)); d, r = divmod(sec, 86400); h, r = divmod(r, 3600); m, x = divmod(r, 60)
            return f"{sign}{d}d {h:02d}:{m:02d}:{x:02d}"
        for sym in (list(s.symbols) if s is not None else []):
            tfs = [r[0] for r in con.execute("SELECT DISTINCT timeframe FROM market_candles WHERE symbol=?", (sym,))]
            row = con.execute("SELECT timestamp FROM market_candles WHERE symbol=? AND timeframe='1m' ORDER BY timestamp DESC LIMIT 1", (sym,)).fetchone()
            n = con.execute("SELECT COUNT(*) FROM market_candles WHERE symbol=? AND timeframe='1m'", (sym,)).fetchone()[0]
            if row is None: print(f"  {sym}: no 1m candles stored (timeframes present: {tfs or 'none'})"); continue
            ts = dt.datetime.fromisoformat(row[0])
            if ts.tzinfo is None: print(f"  {sym}: latest={row[0]} is timezone-naive -> age CANNOT be reliably determined"); continue
            since_open = (now - ts).total_seconds(); since_close = since_open - 60
            print(f"  {sym}: 1m rows={n} | latest open={ts.isoformat()} | age since open={fmt(since_open)} | age since close={fmt(since_close)}"
                  + (" | FUTURE TIMESTAMP" if since_open < 0 else ""))
    con.close()
except Exception as exc:
    print("CANNOT BE DETERMINED:", type(exc).__name__, "-", exc)
'@
$py | python -B -

# ---- item 4: processes that may be using the database (indicators only) ----
Write-Host "`n=== 4. Processes / files that indicate the database is in use"
$procs = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(python|pythonw|py)(\.exe)?$' })
$atlas = @($procs | Where-Object { $_.CommandLine -match 'ATLAS|app[\\/.]main|-m app' })
"python processes running: $($procs.Count) | ATLAS-looking: $($atlas.Count)"
$atlas | ForEach-Object { "{0}  {1}" -f $_.ProcessId, (($_.CommandLine -replace '\s+',' ').Substring(0,[Math]::Min(150,$_.CommandLine.Length))) }
foreach ($sfx in '-journal','-wal','-shm') { "sidecar atlas.db$sfx exists: " + (Test-Path "E:\ATLAS\data\atlas.db$sfx") }
"NOTE: this cannot PROVE the file is unused (antivirus/backup/DB-browser tools may hold it). Sysinternals handle.exe is the reliable check."

# ---- item 5: git baseline (--no-optional-locks => git does not refresh/write the index) ----
Write-Host "`n=== 5. Git baseline"
$branch = (git --no-optional-locks rev-parse --abbrev-ref HEAD)
$head   = (git --no-optional-locks rev-parse HEAD)
"branch: $branch   (baseline: $expectedBranch)  match: $($branch -eq $expectedBranch)"
"HEAD:   $head"
"baseline HEAD: $expectedHead  match: $($head -eq $expectedHead)"
$st = @(git --no-optional-locks status --porcelain=v1 -uall)
$untracked = @($st | Where-Object { $_ -match '^\?\?' })
$tracked   = @($st | Where-Object { $_ -notmatch '^\?\?' })
"tracked changes: $($tracked.Count)  (baseline 17)   untracked: $($untracked.Count)  (baseline 11)"
"--- tracked changes";  $tracked
"--- untracked";        $untracked
