#!/usr/bin/env python3
"""Shadow dual-run compare: Python (prod port) vs Rust (shadow port).
Same session cookie, same DB. Reports per-endpoint status + field diffs.
Usage: SESSION=<token> python3 shadow_compare.py [py_base] [rs_base]
Never prints the token. Read-only GETs only.
"""
import json, os, sys, urllib.request, urllib.error

PY = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
RS = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8001"
SESSION = os.environ.get("SESSION", "")
ENDPOINTS = [
    "/api/config", "/api/me", "/api/estimates", "/api/history/today",
    "/api/rank/returns?period=1y&cat=all", "/api/rank/returns?period=daily&cat=gp",
    "/api/rank/vol?cat=all&window=1y", "/api/rank/ratio?cat=all&window=1y",
    "/api/rank/qdii-us", "/api/rank/sector-flow?kind=industry",
    "/api/rank/sector-flow?kind=concept", "/api/rank/stock-flow",
]
# volatile fields excluded from diff
SKIP = {"age_s", "started_at", "eta_seconds"}

def get(base, path):
    req = urllib.request.Request(base + path,
        headers={"Cookie": f"session={SESSION}"} if SESSION else {})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}

def diff(a, b, path="", out=None):
    out = [] if out is None else out
    if len(out) > 20:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k in SKIP:
                continue
            if k not in a or k not in b:
                out.append(f"{path}.{k}: py={'<missing>' if k not in a else 'present'} rs={'<missing>' if k not in b else 'present'}")
            else:
                diff(a[k], b[k], f"{path}.{k}", out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: len py={len(a)} rs={len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, f"{path}[{i}]", out)
    elif isinstance(a, float) or isinstance(b, float):
        try:
            if abs(float(a) - float(b)) > 1e-9:
                out.append(f"{path}: py={a} rs={b}")
        except (TypeError, ValueError):
            out.append(f"{path}: py={a!r} rs={b!r}")
    elif a != b:
        out.append(f"{path}: py={a!r} rs={b!r}")
    return out

bad = 0
for ep in ENDPOINTS:
    ps, pd = get(PY, ep)
    rs, rd = get(RS, ep)
    d = diff(pd, rd)
    status = "OK " if ps == rs and not d else "DIFF"
    if status == "DIFF":
        bad += 1
    print(f"{status} {ep} py={ps} rs={rs} diffs={len(d)}")
    for line in d[:10]:
        print(f"     {line}")
print(f"\n{len(ENDPOINTS)-bad}/{len(ENDPOINTS)} endpoints identical")
sys.exit(1 if bad else 0)
