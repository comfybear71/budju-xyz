from datetime import datetime
import pool_history_report as ph


def test_summary_and_messages():
    dep = [{"userId": "A" * 44, "amount": 500, "currency": "USDC", "timestamp": datetime(2026, 3, 2), "status": "completed", "txHash": "5" * 60},
           {"userId": "B" * 44, "amount": 100, "currency": "AUD", "timestamp": datetime(2026, 4, 1), "status": "voided"}]
    wd = [{"userId": "A" * 44, "amount": 520, "currency": "USDC", "timestamp": datetime(2026, 10, 5), "status": "completed"}]
    s = ph.summarise(dep, wd)
    assert s["first"] == "2026-03-02" and s["last"] == "2026-10-05" and len(s["per"]) == 1       # the voided one is left out
    a = next(iter(s["per"].values()))
    assert a["in"] == 500 and a["out"] == 520
    msgs = ph.messages(s, ["A" * 44])
    assert "(admin)" in msgs[0] and "▼ out" in msgs[1] and ("tx " + "5" * 60) in msgs[1]
    assert "no deposit" in ph.messages(ph.summarise([], []))[0]
