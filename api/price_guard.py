# ==========================================
# Never trade on old prices (pure — no database / network)
# ==========================================
# If CoinGecko stops answering (credits used up, outage), get_prices_for_coins() quietly returns the last prices it remembers, however old.
# The bot used to carry on trading on them. Now any coin whose price is older than MAX_PRICE_AGE_S is left out of that run, and Telegram says so.

MAX_PRICE_AGE_S = 15 * 60       # the bot runs every 5 minutes and re-fetches every 2, so a healthy price is never this old


def stale_codes(ages, max_age=MAX_PRICE_AGE_S):
    """ages: {code: seconds since that price was fetched, or None when unknown}. -> sorted codes that are too old or have no known age."""
    return sorted(c for c, a in (ages or {}).items() if a is None or a > max_age)
