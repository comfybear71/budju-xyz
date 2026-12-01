import price_guard as pg
import alerts


def test_stale_codes_flags_old_and_unknown_prices():
    assert pg.stale_codes({"BTC": 30.0, "ETH": 1200.0, "SOL": None}) == ["ETH", "SOL"]
    assert pg.stale_codes({}) == [] and pg.stale_codes(None) == []


def test_the_alert_line_becomes_a_telegram_warning():
    line = "Prices: 3 coin(s) skipped — price older than 15 minutes (BTC, ETH, SOL)"
    problems = alerts.find_problems([line])
    assert len(problems) == 1 and "out of date for 3 coin(s)" in problems[0][1]
