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
ORG_403 = {"type": "error", "error": {"type": "permission_error", "message": "OAuth authentication is currently not allowed for this organization.",
                                      "details": {"error_code": "oauth_not_allowed_for_organization"}}}


def http_error(code, body=None, headers=None, profile=None):
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    e = urllib.error.HTTPError(cr.USAGE_URL, code, "refused", hdrs, io.BytesIO(json.dumps(body or {}).encode()))
    return e if profile is None else cr.UsageRefused(e, profile)


class Api:
    """Fake OAuth endpoints: answers[token] is (profile, usage) or an exception to raise; calls lists tokens sent."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def __call__(self, token):
        self.calls.append(token)
        got = self.answers[token]
        if isinstance(got, Exception):
            raise got
        return got


def reading_world(world, **answers):
    ctx, cd, _ = world
    ctx.read_account = Api(**answers)
    return ctx, cd, cr.Prober(ctx)


def later(ctx, seconds):
    ctx.now = lambda: NOW + seconds


def epoch(iso):
    return dt.datetime.fromisoformat(iso).timestamp()


def test_the_view_shows_limits_seat_failures_and_the_active_dir_sessions_without_any_token(world):
    _, cd, _ = world
    session(cd, 1, "s1")
    write_turns(cd, "s1", {"type": "ai-title", "aiTitle": "Fix the login bug"})
    ctx, cd, prober = reading_world(world, **{"acc-a": (SEAT, USAGE), "acc-b": http_error(403, ORG_403, profile=NO_SEAT)})

    prober.round()
    view = cr.accounts_view(ctx, prober.snapshot())

    a, b = view["accounts"]
    assert (a["email"], a["state"], a["active_on"], a["seat"]) == ("a@x.com", "active", [str(cd)], "team_tier_1")
    assert a["limits"] == [
        {"kind": "session", "group": None, "percent": 42, "severity": "normal", "resets_at": epoch(RESET_5H), "is_active": True},
        {"kind": "weekly_all", "group": None, "percent": 10, "severity": "normal", "resets_at": epoch(RESET_WEEK), "is_active": False},
        {"kind": "weekly_scoped", "group": "opus", "percent": 3, "severity": "normal", "resets_at": None, "is_active": False}]
    assert (a["read_at"], a["error"], a["token_expires"]) == (NOW, None, NOW + 3600)
    assert (b["email"], b["state"], b["active_on"], b["seat"], b["limits"], b["read_at"]) == (
        "b@x.com", "failed", [], "unassigned", None, None)
    assert b["failed"] == {"since": NOW, "reason": "HTTP 403 oauth_not_allowed_for_organization: OAuth authentication is "
                                                   "currently not allowed for this organization.", "retry": NOW + cr.PROBE_EVERY}
    assert view["dirs"] == [{"dir": str(cd), "email": "a@x.com", "sessions": [
        {"pid": 1, "pane": "%1", "title": "Fix the login bug", "status": "idle"},
        {"pid": 2, "pane": "%2", "title": None, "status": None}]}]
    text = json.dumps(view)
    assert "acc-" not in text and "ref-" not in text and "claudeAiOauth" not in text


def test_an_idle_account_its_organization_refuses_fails_and_comes_back_once_it_reads(world):
    ctx, _, prober = reading_world(world, **{"acc-a": (SEAT, USAGE), "acc-b": http_error(403, ORG_403, profile=NO_SEAT)})

    prober.round()

    dead = cr.load_state(ctx)["dead"]["b@x.com"]
    assert (dead["by"], dead["reason"]) == ("probe", "HTTP 403 oauth_not_allowed_for_organization: OAuth authentication "
                                                     "is currently not allowed for this organization.")
    assert cr.next_available(ctx, "a@x.com") is None

    ctx.read_account.answers["acc-b"] = (NO_SEAT, USAGE)
    later(ctx, cr.PROBE_EVERY)
    prober.round()

    assert "b@x.com" not in cr.load_state(ctx)["dead"]
    assert cr.next_available(ctx, "a@x.com") == "b@x.com"
    assert "account_recovered email=b@x.com" in ctx.out.getvalue()


def test_a_reading_that_works_does_not_clear_an_expired_refresh_token(world):
    ctx, _, prober = reading_world(world, **{"acc-a": (SEAT, USAGE), "acc-b": (NO_SEAT, USAGE)})
    cr._mark_dead(ctx, "b@x.com", '{"error": "invalid_grant", "error_description": "Invalid refresh token"}')

    prober.round()

    assert "invalid_grant" in cr.load_state(ctx)["dead"]["b@x.com"]["reason"]
    assert cr.next_available(ctx, "a@x.com") is None


def test_a_refusal_on_the_live_account_moves_its_config_dir_on_the_next_tick(world):
    ctx, cd, prober = reading_world(world, **{"acc-a": http_error(403, ORG_403, profile=SEAT), "acc-b": (NO_SEAT, USAGE)})
    r = cr.Rotator(ctx)
    r.tick()

    prober.round()
    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"
    assert cr.load_state(ctx)["dead"]["a@x.com"]["by"] == "probe"
    assert ctx.read_account.calls == ["acc-a", "acc-b"]


def test_a_rate_limited_reading_keeps_the_last_values_and_backs_off(world):
    ctx, _, prober = reading_world(world, **{"acc-a": (SEAT, USAGE), "acc-b": (NO_SEAT, USAGE)})
    prober.round()
    ctx.read_account.answers["acc-a"] = http_error(429, {"error": {"type": "rate_limit_error"}}, {"Retry-After": "300"})

    later(ctx, cr.PROBE_EVERY)
    prober.round()
    later(ctx, cr.PROBE_EVERY + 299)
    prober.round()

    a = cr.accounts_view(ctx, prober.snapshot())["accounts"][0]
    assert (a["seat"], a["read_at"], a["limits"][0]["percent"]) == ("team_tier_1", NOW, 42)
    assert (a["error"], a["error_at"]) == ("HTTP 429", NOW + cr.PROBE_EVERY)
    assert ctx.read_account.calls.count("acc-a") == 2
    assert "a@x.com" not in cr.load_state(ctx)["dead"]
    assert "account_unreadable email=a@x.com reason=HTTP 429" in ctx.out.getvalue()

    later(ctx, cr.PROBE_EVERY + 300)
    prober.round()

    assert ctx.read_account.calls.count("acc-a") == 3


def test_an_expired_token_is_not_sent(world):
    ctx, _, prober = reading_world(world, **{"acc-a": (SEAT, USAGE), "acc-b": (NO_SEAT, USAGE)})
    later(ctx, 3600)

    prober.round()

    assert ctx.read_account.calls == []
    assert [a["error"] for a in cr.accounts_view(ctx, prober.snapshot())["accounts"]] == ["token expired", "token expired"]


def test_the_page_is_served_on_localhost_only(world):
    ctx, _, prober = reading_world(world, **{"acc-a": (SEAT, USAGE), "acc-b": (NO_SEAT, USAGE)})
    prober.round()
    server = cr.serve_accounts(ctx, prober, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/accounts") as r:
            view = json.load(r)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
            page = r.read().decode()
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/accounts/a@x.com.json")
            missing = None
        except urllib.error.HTTPError as e:
            missing = e.code
    finally:
        server.shutdown()
        server.server_close()

    assert host == "127.0.0.1"
    assert [a["email"] for a in view["accounts"]] == ["a@x.com", "b@x.com"]
    assert page.startswith("<!DOCTYPE html>") and "/api/accounts" in page
    assert missing == 404
