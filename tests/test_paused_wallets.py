import paused_wallets as pw

ADMIN = ["AAA"]


def test_admin_is_paused_by_default_and_can_be_resumed_with_an_env_var():
    assert pw.paused_wallets({}, ADMIN) == {"AAA"}
    assert pw.paused_wallets({"CRON_RESUME_ADMIN": "1"}, ADMIN) == set()


def test_extra_wallets_can_be_paused_from_the_environment():
    assert pw.paused_wallets({"CRON_SKIP_WALLETS": " BBB , CCC ", "CRON_RESUME_ADMIN": "yes"}, ADMIN) == {"BBB", "CCC"}
