# ==========================================
# One-off, read-only: who put money into / took money out of the old pooled account, and when (pure formatting)
# ==========================================
# Built from BUDJU's own records (the `deposits` and `withdrawals` collections, written while the pool was shared). It changes nothing and is sent
# once to Telegram, so the account's history before and after the move to separate accounts can be shown to Swyftx support if they ask.

from typing import Dict, Iterable, List


def short(w) -> str:
    w = str(w or "?")
    return w if len(w) < 10 else f"{w[:4]}…{w[-4:]}"


def _day(ts) -> str:
    return ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else str(ts or "")[:10]


def summarise(deposits: Iterable[Dict], withdrawals: Iterable[Dict]) -> Dict:
    """Per person: first/last date, count and total in each direction (completed records only), plus the overall first and last dates."""
    per: Dict[str, Dict] = {}
    rows: List[Dict] = []
    for kind, docs in (("in", deposits), ("out", withdrawals)):
        for d in docs:
            if d.get("status") in ("voided", "failed"):
                continue
            who, amt = d.get("userId") or d.get("walletAddress") or "?", float(d.get("amount") or 0)
            day = _day(d.get("timestamp"))
            p = per.setdefault(who, {"in": 0.0, "out": 0.0, "nIn": 0, "nOut": 0, "first": day, "last": day, "cur": set()})
            p["in" if kind == "in" else "out"] += amt
            p["nIn" if kind == "in" else "nOut"] += 1
            p["first"], p["last"] = min(p["first"], day), max(p["last"], day)
            p["cur"].add(str(d.get("currency") or ""))
            rows.append({"day": day, "kind": kind, "who": who, "amt": amt, "cur": d.get("currency") or "", "tx": str(d.get("txHash") or "")})
    rows.sort(key=lambda r: (r["day"], r["kind"]))
    return {"per": per, "rows": rows, "first": rows[0]["day"] if rows else None, "last": rows[-1]["day"] if rows else None}


def messages(s: Dict, admin_wallets: Iterable[str] = ()) -> List[str]:
    admins = set(admin_wallets or [])
    if not s["rows"]:
        return ["📒 Pooled-account history: no deposit or withdrawal records found."]
    head = [f"📒 Pooled-account history (from our own records)\nFirst record {s['first']}, last record {s['last']}. People: {len(s['per'])}."]
    for who, p in sorted(s["per"].items(), key=lambda kv: kv[1]["first"]):
        tag = " (admin)" if who in admins else ""
        head.append(f"{short(who)}{tag}: put in {p['in']:,.2f} ({p['nIn']}×), took out {p['out']:,.2f} ({p['nOut']}×), {p['first']} → {p['last']} [{'/'.join(sorted(c for c in p['cur'] if c)) or '?'}]")
    lines = ["Every record:"] + [f"{r['day']} {'▲ in ' if r['kind'] == 'in' else '▼ out'} {short(r['who'])} {r['amt']:,.2f} {r['cur']}" + (f"\n   tx {r['tx']}" if r["tx"] and not r["tx"].startswith("auto") and len(r["tx"]) > 20 else "") for r in s["rows"]]
    return ["\n".join(head), "\n".join(lines)]
