import claude_rotate_overlay as ov
from test_accounts_page import ORG_403, SEAT_B, USAGE, cold_start, http_error, idle, reading_world, rounds, usage, view_of
from test_wake import NOW, cr, world  # noqa: F401


def test_ac1_a_limit_whose_reset_has_passed_is_served_at_0_percent_until_the_next_read(world):
    ctx, _, prober, _ = reading_world(world, b=(SEAT_B, usage(("session", 100, NOW + 100), ("weekly_all", 81, NOW + 86400),
                                                              ("weekly_scoped", 100, NOW + 60))))
    idle(ctx)
    cold_start(ctx, prober)
    ctx.now = lambda: NOW + 200

    b = view_of(ctx, prober, "b@x.com")

    assert [(x["kind"], x["percent"], x["resets_at"]) for x in b["limits"]] == [
        ("session", 0, NOW + 100), ("weekly_all", 81, NOW + 86400), ("weekly_scoped", 0, NOW + 60)]
    shown = ov.account(b)
    assert (shown.session, shown.weekly, shown.scoped) == (0, 81, 0)
    assert [x["percent"] for x in prober.snapshot()["b@x.com"]["limits"]] == [100, 81, 100]


def test_ac2_an_account_refused_with_a_403_is_read_at_once_when_it_comes_back_with_a_new_token(world):
    refused = http_error(403, ORG_403)
    ctx, _, prober, api = reading_world(world, b=(refused, refused))
    idle(ctx)
    cold_start(ctx, prober)
    assert cr.load_state(ctx)["dead"]["b@x.com"]["by"] == "probe"
    assert "acc-b" not in str(prober.snapshot()["b@x.com"])

    api.answers["acc-b2"] = {"profile": SEAT_B, "usage": USAGE}
    ctx.refresh_oauth = lambda o, ms: {**o, "accessToken": "acc-b2", "refreshToken": "ref-b2"}
    ctx.now = lambda: NOW + 40
    assert cr.renew(ctx, "b@x.com") == "ok"
    rounds(ctx, prober, 40, 50)

    assert api.sent("profile", "acc-b2") == [40]
    assert api.sent("usage", "acc-b2") == [50]
    b = view_of(ctx, prober, "b@x.com")
    assert (b["state"], b["seat"], b["read_at"], b["read_note"]) == ("available", "team_tier_1", NOW + 50, None)
    assert [x["percent"] for x in b["limits"]] == [42, 10, 3]
