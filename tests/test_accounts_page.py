import datetime as dt
import email.message
import io
import json
import threading
import urllib.error
import urllib.request

from test_wake import NOW, cr, session, world, write_turns  # noqa: F401

RESET_5H = "2027-01-15T10:00:00+00:00"
RESET_WEEK = "2027-01-20T08:00:00+00:00"
USAGE = {"five_hour": {"utilization": 42.0, "resets_at": RESET_5H},
         "seven_day": {"utilization": 10.0, "resets_at": RESET_WEEK},
         "limits": [{"kind": "session", "group": None, "percent": 42, "severity": "normal", "resets_at": RESET_5H,
                     "is_active": True},
                    {"kind": "weekly_all", "group": None, "percent": 10, "severity": "normal", "resets_at": RESET_WEEK,
                     "is_active": False},
                    {"kind": "weekly_scoped", "group": "opus", "percent": 3, "severity": "normal", "resets_at": None,
                     "is_active": False}]}
SEAT = {"account": {"email": "a@x.com"}, "organization": {"seat_tier": "team_tier_1"}}
NO_SEAT = {"account": {"email": "b@x.com"}, "organization": {"seat_tier": "unassigned"}}
SEAT_B = {"account": {"email": "b@x.com"}, "organization": {"seat_tier": "team_tier_1"}}
ORG_403 = {"type": "error", "error": {"type": "permission_error", "message": "OAuth authentication is currently not allowed for this organization.",
                                      "details": {"error_code": "oauth_not_allowed_for_organization"}}}
ORG_403_TEXT = "HTTP 403 oauth_not_allowed_for_organization: OAuth authentication is currently not allowed for this organization."


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


def usage(*limits):
    """A usage answer with the given (kind, percent, resets_at epoch or None) limits."""
    return {"limits": [{"kind": k, "group": None, "percent": p, "severity": "normal", "resets_at": iso(r) if r else None,
                        "is_active": False} for k, p, r in limits]}


def http_error(code, body=None, headers=None):
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return urllib.error.HTTPError(cr.USAGE_URL, code, "refused", hdrs, io.BytesIO(json.dumps(body or {}).encode()))


class Api:
    """Fake OAuth endpoints: answers[token] = {"profile": ..., "usage": ...}, each a reply or an exception to raise;
    calls lists (endpoint, token, time) of every request sent."""

    def __init__(self, ctx, answers):
        self.ctx = ctx
        self.answers = answers
        self.calls = []

    def answer(self, endpoint, token):
        self.calls.append((endpoint, token, self.ctx.now()))
        got = self.answers[token][endpoint]
        if isinstance(got, Exception):
            raise got
        return got

    def profile(self, token):
        return self.answer("profile", token)

    def usage(self, token):
        return self.answer("usage", token)

    def sent(self, endpoint, token):
        """The times endpoint was asked for token, relative to NOW."""
        return [t - NOW for e, tok, t in self.calls if (e, tok) == (endpoint, token)]


def reading_world(world, a=(SEAT, USAGE), b=(NO_SEAT, USAGE)):
    ctx, cd, _ = world
    api = Api(ctx, {"acc-a": {"profile": a[0], "usage": a[1]}, "acc-b": {"profile": b[0], "usage": b[1]}})
    ctx.read_profile, ctx.read_usage = api.profile, api.usage
    return ctx, cd, cr.Prober(ctx), api


def idle(ctx):
    """No config dir is watched, so both accounts are idle and read with their vault tokens."""
    cr.save_config(ctx, {"config_dirs": [], "order": ["a@x.com", "b@x.com"]})


def at(ctx, seconds):
    ctx.now = lambda: NOW + seconds


def rounds(ctx, prober, *times):
    """One reader round at each of the given times (seconds after NOW)."""
    for t in times:
        at(ctx, t)
        prober.round()


def cold_start(ctx, prober):
    """The four requests of a cold start (a profile, a usage, b profile, b usage), one per stagger step."""
    rounds(ctx, prober, *(i * cr.STAGGER for i in range(4)))


def statusline_cache(cd, fetched, five, week, fable):
    win = lambda w: {"pct": w[0], "reset": w[1]}  # noqa: E731
    (cd / ".usage-cache.json").write_text(json.dumps({"fetched": fetched, "five": win(five), "week": win(week),
                                                       "fable": win(fable)}))


def view_of(ctx, prober, email):
    return next(a for a in cr.accounts_view(ctx, prober.snapshot())["accounts"] if a["email"] == email)


def epoch(iso_s):
    return dt.datetime.fromisoformat(iso_s).timestamp()


def test_the_view_shows_limits_seat_failures_and_the_active_dir_sessions_without_any_token(world):
    _, cd, _ = world
    session(cd, 1, "s1")
    write_turns(cd, "s1", {"type": "ai-title", "aiTitle": "Fix the login bug"})
    ctx, cd, prober, _ = reading_world(world, b=(NO_SEAT, http_error(403, ORG_403)))

    cold_start(ctx, prober)
    view = cr.accounts_view(ctx, prober.snapshot())

    a, b = view["accounts"]
    assert (a["email"], a["state"], a["active_on"], a["seat"]) == ("a@x.com", "active", [str(cd)], "team_tier_1")
    assert a["limits"] == [
        {"kind": "session", "group": None, "percent": 42, "severity": "normal", "resets_at": epoch(RESET_5H), "is_active": True},
        {"kind": "weekly_all", "group": None, "percent": 10, "severity": "normal", "resets_at": epoch(RESET_WEEK), "is_active": False},
        {"kind": "weekly_scoped", "group": "opus", "percent": 3, "severity": "normal", "resets_at": None, "is_active": False}]
    assert (a["read_at"], a["read_note"], a["token_expires"]) == (NOW + 10, None, NOW + 3600)
    assert (b["email"], b["state"], b["active_on"], b["seat"], b["limits"], b["read_at"], b["read_note"]) == (
        "b@x.com", "failed", [], "unassigned", None, None, None)
    assert b["failed"] == {"since": NOW + 30, "reason": ORG_403_TEXT, "login": False, "retry": NOW + 30 + cr.IDLE_EVERY}
    assert view["dirs"] == [{"dir": str(cd), "email": "a@x.com", "sessions": [
        {"pid": 1, "pane": "%1", "title": "Fix the login bug", "status": "idle"},
        {"pid": 2, "pane": "%2", "title": None, "status": None}]}]
    text = json.dumps(view)
    assert "acc-" not in text and "ref-" not in text and "claudeAiOauth" not in text


def test_an_idle_account_its_organization_refuses_fails_and_comes_back_once_its_seat_is_assigned(world):
    ctx, _, prober, api = reading_world(world, b=(NO_SEAT, http_error(403, ORG_403)))

    cold_start(ctx, prober)

    dead = cr.load_state(ctx)["dead"]["b@x.com"]
    assert (dead["by"], dead["reason"]) == ("probe", ORG_403_TEXT)
    assert cr.next_available(ctx, "a@x.com") is None

    rounds(ctx, prober, 40)
    api.answers["acc-b"] = {"profile": SEAT_B, "usage": USAGE}
    rounds(ctx, prober, *range(50, 360, 10))

    assert api.sent("profile", "acc-b") == [20, 40, 340]
    assert api.sent("usage", "acc-b") == [30, 330, 350]
    assert "b@x.com" not in cr.load_state(ctx)["dead"]
    assert cr.next_available(ctx, "a@x.com") == "b@x.com"
    assert "account_recovered email=b@x.com" in ctx.out.getvalue()


def test_an_idle_account_refused_with_a_401_shows_its_login_expired(world):
    revoked = {"type": "error", "error": {"type": "authentication_error", "message": "OAuth token has been revoked."}}
    ctx, _, prober, _ = reading_world(world, b=(http_error(401, revoked), USAGE))
    idle(ctx)

    cold_start(ctx, prober)

    assert view_of(ctx, prober, "b@x.com")["failed"]["login"] is True
    assert view_of(ctx, prober, "a@x.com")["failed"] is None


def test_a_refresh_token_the_server_refuses_shows_the_login_expired(world):
    ctx, _, _ = world
    body = b'{"error": "invalid_grant", "error_description": "Invalid refresh token"}'

    def refused(oauth, ms):
        raise urllib.error.HTTPError(cr.TOKEN_URL, 400, "refused", email.message.Message(), io.BytesIO(body))
    ctx.refresh_oauth = refused

    assert cr.renew(ctx, "b@x.com") == "dead"
    failed = next(a for a in cr.accounts_view(ctx, {})["accounts"] if a["email"] == "b@x.com")["failed"]
    assert (failed["reason"], failed["login"]) == (body.decode(), True)


def test_a_reading_that_works_does_not_clear_an_expired_refresh_token(world):
    ctx, _, prober, _ = reading_world(world, b=(SEAT_B, USAGE))
    cr._mark_dead(ctx, "b@x.com", '{"error": "invalid_grant", "error_description": "Invalid refresh token"}')

    cold_start(ctx, prober)

    assert "invalid_grant" in cr.load_state(ctx)["dead"]["b@x.com"]["reason"]
    assert cr.next_available(ctx, "a@x.com") is None


def test_a_refusal_on_the_live_account_moves_its_config_dir_on_the_next_tick(world):
    ctx, cd, prober, api = reading_world(world, a=(SEAT, http_error(403, ORG_403)))
    r = cr.Rotator(ctx)
    r.tick()

    rounds(ctx, prober, 0, 10)
    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"
    assert cr.load_state(ctx)["dead"]["a@x.com"]["by"] == "probe"
    assert [(e, tok) for e, tok, _ in api.calls] == [("profile", "acc-a"), ("usage", "acc-a")]


def test_an_idle_account_is_read_again_every_5_minutes_with_its_seat_and_just_after_a_reset(world):
    ctx, _, prober, api = reading_world(world, b=(NO_SEAT, usage(("session", 80, NOW + 1100), ("weekly_all", 30, NOW + 86400))))
    idle(ctx)

    rounds(ctx, prober, *range(0, 1600, 10))

    assert api.sent("usage", "acc-b") == [30, 330, 630, 930, 1160, 1460]
    assert api.sent("usage", "acc-a") == [10, 310, 610, 910, 1210, 1510]
    assert api.sent("profile", "acc-a") == [0, 300, 600, 900, 1200, 1500]
    assert api.sent("profile", "acc-b") == [20, 320, 620, 920, 1220, 1520]


def test_the_live_account_takes_a_fresh_statusline_cache_instead_of_a_request_and_ignores_one_older_than_the_switch(world):
    ctx, cd, prober, api = reading_world(world)
    statusline_cache(cd, NOW - 60, (77, NOW + 3000), (20, NOW + 86400), (5, NOW + 90000))

    rounds(ctx, prober, 0, 10, 20, 30)

    assert api.sent("usage", "acc-a") == []
    a = view_of(ctx, prober, "a@x.com")
    assert [(lim["kind"], lim["percent"], lim["resets_at"]) for lim in a["limits"]] == [
        ("session", 77, NOW + 3000), ("weekly_all", 20, NOW + 86400), ("weekly_scoped", 5, NOW + 90000)]
    assert (a["read_at"], a["read_note"]) == (NOW - 60, None)

    st = cr.load_state(ctx)
    st["switched_at"][str(cd)] = NOW + 50
    cr.save_state(ctx, st)
    statusline_cache(cd, NOW + 40, (99, NOW + 3000), (99, NOW + 86400), (99, NOW + 90000))
    rounds(ctx, prober, *range(60, 350, 10))

    assert view_of(ctx, prober, "a@x.com")["limits"][0]["percent"] == 77
    assert api.sent("usage", "acc-a") == []

    rounds(ctx, prober, 350)

    assert api.sent("usage", "acc-a") == [350]
    assert view_of(ctx, prober, "a@x.com")["limits"][0]["percent"] == 42


def test_a_429_waits_exactly_its_retry_after_keeps_the_last_numbers_and_shows_no_error(world):
    ctx, _, prober, api = reading_world(world)
    idle(ctx)
    cold_start(ctx, prober)
    api.answers["acc-a"]["usage"] = http_error(429, {"error": {"type": "rate_limit_error"}}, {"Retry-After": "1639"})

    rounds(ctx, prober, 300, 310)

    assert prober.snapshot()["a@x.com"]["retry"] == NOW + 310 + 1639
    a = view_of(ctx, prober, "a@x.com")
    assert (a["seat"], a["read_at"], a["limits"][0]["percent"], a["read_note"]) == ("team_tier_1", NOW + 10, 42, "HTTP 429")
    assert "error" not in json.dumps(a)
    assert "a@x.com" not in cr.load_state(ctx)["dead"]
    assert "account_unreadable email=a@x.com reason=HTTP 429" in ctx.out.getvalue()

    rounds(ctx, prober, *range(320, 1940, 10), 1948)
    assert api.sent("usage", "acc-a") == [10, 310]
    assert api.sent("profile", "acc-a") == [0, 300, 600, 900, 1200, 1500, 1800]

    rounds(ctx, prober, 1949)
    assert api.sent("usage", "acc-a") == [10, 310, 1949]


def test_a_429_with_retry_after_0_backs_off_instead_of_asking_again_at_once(world):
    ctx, _, prober, api = reading_world(world)
    idle(ctx)
    cold_start(ctx, prober)
    api.answers["acc-a"]["usage"] = http_error(429, {"error": {"type": "rate_limit_error"}}, {"Retry-After": "0"})

    rounds(ctx, prober, 300, 310)
    assert prober.snapshot()["a@x.com"]["retry"] == NOW + 310 + cr.BACKOFF_MIN

    rounds(ctx, prober, *range(320, 600, 10), 310 + cr.BACKOFF_MIN - 1)
    assert api.sent("usage", "acc-a") == [10, 310]


def test_readings_survive_a_restart_and_a_cold_start_sends_at_most_one_request_per_10_seconds(world):
    ctx, _, prober, api = reading_world(world)

    rounds(ctx, prober, 0)
    assert len(api.calls) == 1
    rounds(ctx, prober, 5, 9)
    assert len(api.calls) == 1
    rounds(ctx, prober, 10)
    assert len(api.calls) == 2
    rounds(ctx, prober, 20, 30)
    assert [t - NOW for _, _, t in api.calls] == [0, 10, 20, 30]

    again = cr.Prober(ctx)
    assert again.snapshot() == prober.snapshot()
    rounds(ctx, again, 40, 50, 60)

    assert len(api.calls) == 4
    a = view_of(ctx, again, "a@x.com")
    assert (a["seat"], a["read_at"], a["limits"][0]["percent"]) == ("team_tier_1", NOW + 10, 42)


def test_on_limit_takes_the_reset_from_the_last_reading_without_asking_the_usage_endpoint(world):
    ctx, cd, prober, _ = reading_world(world, a=(SEAT, usage(("session", 100, NOW + 1800), ("weekly_all", 100, NOW + 5000),
                                                             ("weekly_scoped", 50, NOW + 9000))))
    rounds(ctx, prober, 0, 10)
    asked = []
    ctx.usage_reset = lambda tok: asked.append(tok) or NOW + 60

    cr.Rotator(ctx).on_limit(str(cd), [cr.Hit("limit", "usage limit reached", None, "u1")])

    assert asked == []
    assert cr.load_state(ctx)["limited"]["a@x.com"] == NOW + 5000
    assert cr.current_email(str(cd)) == "b@x.com"


def test_a_probe_failed_account_with_a_seat_recovers_although_usage_answers_429(world):
    ctx, _, prober, _ = reading_world(world, b=(SEAT_B, http_error(429, {}, {"Retry-After": "600"})))
    cr._mark_dead(ctx, "b@x.com", ORG_403_TEXT, by="probe")

    cold_start(ctx, prober)

    assert "b@x.com" not in cr.load_state(ctx)["dead"]
    assert "account_recovered email=b@x.com" in ctx.out.getvalue()


def test_a_licence_given_back_during_the_wait_of_a_rate_limit_is_seen_within_5_minutes(world):
    ctx, _, prober, api = reading_world(world, b=(SEAT_B, http_error(429, {}, {"Retry-After": "3600"})))
    cold_start(ctx, prober)
    api.answers["acc-b"]["profile"] = NO_SEAT
    at(ctx, 100)
    cr._mark_dead(ctx, "b@x.com", "Claude Code can't use your Claude subscription", by="probe")
    rounds(ctx, prober, *range(110, 360, 10))
    assert view_of(ctx, prober, "b@x.com")["state"] == "failed"

    api.answers["acc-b"]["profile"] = SEAT_B
    rounds(ctx, prober, *range(360, 660, 10))

    assert cr.next_available(ctx, "a@x.com") == "b@x.com"
    assert api.sent("usage", "acc-b") == [30]


def test_an_account_refused_although_it_has_a_licence_is_asked_every_5_minutes_and_does_not_hold_back_the_others(world):
    ctx, _, prober, api = reading_world(world, a=(SEAT, http_error(403, ORG_403)), b=(SEAT_B, USAGE))
    idle(ctx)

    rounds(ctx, prober, *range(0, 700, 10))

    assert api.sent("usage", "acc-a") == [10, 310, 610]
    assert len(api.sent("usage", "acc-b")) == 3


def test_an_expired_token_is_not_sent(world):
    ctx, _, prober, api = reading_world(world)
    at(ctx, 3600)

    prober.round()

    assert api.calls == []
    assert [a["read_note"] for a in cr.accounts_view(ctx, prober.snapshot())["accounts"]] == ["token expired", "token expired"]


def test_the_accounts_are_served_as_json_on_localhost_only_and_there_is_no_page(world):
    ctx, _, prober, _ = reading_world(world)
    cold_start(ctx, prober)
    server = cr.serve_accounts(ctx, prober, cr.Rotator(ctx), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/accounts") as r:
            view = json.load(r)
        missing = []
        for path in ("/", "/accounts/a@x.com.json"):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{path}")
                missing.append(None)
            except urllib.error.HTTPError as e:
                missing.append(e.code)
    finally:
        server.shutdown()
        server.server_close()

    assert host == "127.0.0.1"
    assert [a["email"] for a in view["accounts"]] == ["a@x.com", "b@x.com"]
    assert missing == [404, 404]
