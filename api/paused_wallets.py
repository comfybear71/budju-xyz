# ==========================================
# Wallets the trading cron leaves alone on purpose (pure — no database / network)
# ==========================================
# The admin (pool) Swyftx account was closed by Swyftx on 28 Nov 2026. Until that is sorted out, the bot skips it quietly: no Swyftx calls, no
# "auth failed" alerts, and the key is not marked invalid. The other wallets are unaffected.
#   * resume the admin account:  set the Vercel environment variable CRON_RESUME_ADMIN=1  (no code change needed)
#   * pause any other wallet:    set CRON_SKIP_WALLETS to a comma-separated list of wallet addresses

PAUSE_ADMIN_ACCOUNT = True


def paused_wallets(env, admin_wallets) -> set:
    skip = {w.strip() for w in str(env.get("CRON_SKIP_WALLETS", "") or "").split(",") if w.strip()}
    resume = str(env.get("CRON_RESUME_ADMIN", "") or "").strip().lower() in ("1", "true", "yes", "on")
    if PAUSE_ADMIN_ACCOUNT and not resume:
        skip |= set(admin_wallets or [])
    return skip
