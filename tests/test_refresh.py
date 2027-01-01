import json
import threading
import urllib.error
import urllib.request

import pytest

from test_accounts_page import NO_SEAT, ORG_403, SEAT_B, USAGE, cold_start, http_error, reading_world, rounds, statusline_cache, view_of
from test_wake import NOW, LIMIT_ERROR, account, cr, oauth, session, world, write_turns  # noqa: F401


def log_in_by_hand(cd, tag):
    """What /login in a session of cd writes."""
    (cd / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth(tag)}))
    (cd / ".claude.json").write_text(json.dumps({"oauthAccount": account(tag)}))


def test_an_asked_rotation_leaves_a_healthy_account_once(world):
    ctx, cd, _ = world
    r = cr.Rotator(ctx)
    r.tick()
    assert cr.current_email(str(cd)) == "a@x.com"

    r.ask()
    assert r.refreshing()
    r.tick()
    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"
    assert not r.refreshing()
    assert "switch reason=refresh" in ctx.out.getvalue()


def test_an_asked_rotation_with_no_account_available_gives_up_after_its_wait(world):
    ctx, cd, _ = world
    cr._mark_dead(ctx, "b@x.com", "no seat", by="probe")
    r = cr.Rotator(ctx)
    r.ask()
    r.tick()
    assert (cr.current_email(str(cd)), r.refreshing()) == ("a@x.com", True)

    ctx.now = lambda: NOW + cr.REFRESH_WAIT + 1
    r.tick()

    assert (cr.current_email(str(cd)), r.refreshing()) == ("a@x.com", False)


def test_a_refresh_finds_the_licence_moved_to_a_failed_account_and_rotates_to_it(world):
    ctx, cd, prober, api = reading_world(world, b=(NO_SEAT, http_error(403, ORG_403)))
    cold_start(ctx, prober)
    r = cr.Rotator(ctx)
    r.tick()
    api.answers["acc-b"] = {"profile": SEAT_B, "usage": USAGE}
    rounds(ctx, prober, 60)
    assert view_of(ctx, prober, "b@x.com")["state"] == "failed"

    prober.refresh()
    r.ask()
    r.tick()
    rounds(ctx, prober, 70, 80)
    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"


def test_a_refresh_does_not_break_the_wait_of_a_rate_limit(world):
    ctx, _, prober, api = reading_world(world, b=(SEAT_B, http_error(429, headers={"Retry-After": "600"})))
    cold_start(ctx, prober)

    prober.refresh()
    rounds(ctx, prober, *range(100, 630, 10), 629)
    assert api.sent("usage", "acc-b") == [30]

    rounds(ctx, prober, *range(630, 670, 10))
    assert len(api.sent("usage", "acc-b")) == 2


def test_a_login_by_hand_does_not_take_the_numbers_of_the_account_before(world):
    ctx, cd, prober, _ = reading_world(world, b=(SEAT_B, USAGE))
    cold_start(ctx, prober)
    statusline_cache(cd, NOW + 40, (100, NOW + 9000), (73, NOW + 86400), (35, NOW + 86400))
    rounds(ctx, prober, 41)
    assert view_of(ctx, prober, "a@x.com")["limits"][0]["percent"] == 100

    log_in_by_hand(cd, "b")
    rounds(ctx, prober, 50)
    assert view_of(ctx, prober, "b@x.com")["limits"][0]["percent"] == 42

    statusline_cache(cd, NOW + 55, (7, NOW + 9000), (24, NOW + 86400), (32, NOW + 86400))
    rounds(ctx, prober, 60)
    assert view_of(ctx, prober, "b@x.com")["limits"][0]["percent"] == 7


def test_a_limit_error_from_before_a_login_by_hand_is_not_the_new_accounts(world):
    ctx, cd, _ = world
    session(cd, 1, "s1")
    r = cr.Rotator(ctx)
    r.tick()
    write_turns(cd, "s1", LIMIT_ERROR)
    log_in_by_hand(cd, "b")

    r.tick()

    assert cr.current_email(str(cd)) == "b@x.com"
    assert "b@x.com" not in cr.load_state(ctx)["limited"]
    assert "login_by_hand" in ctx.out.getvalue()


@pytest.mark.parametrize("path, headers, code, asked", [("/api/refresh", {"X-Claude-Rotate": "1"}, 202, True),
                                                        ("/api/refresh", {}, 403, False), ("/api/accounts", {}, 404, False)])
def test_the_refresh_request_needs_its_header(world, path, headers, code, asked):
    ctx, _, prober, _ = reading_world(world)
    r = cr.Rotator(ctx)
    server = cr.serve_accounts(ctx, prober, r, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{path}", data=b"", method="POST", headers=headers)
        try:
            got = urllib.request.urlopen(req).status
        except urllib.error.HTTPError as e:
            got = e.code
    finally:
        server.shutdown()
        server.server_close()

    assert (got, r.refreshing(), prober.wanted.is_set()) == (code, asked, asked)


@pytest.mark.parametrize("method, path", [("GET", "/api/accounts"), ("POST", "/api/refresh")])
def test_a_request_for_another_host_name_is_refused(world, method, path):
    ctx, _, prober, _ = reading_world(world)
    r = cr.Rotator(ctx)
    server = cr.serve_accounts(ctx, prober, r, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    codes = []
    try:
        for host in (f"evil.example:{port}", f"localhost:{port}"):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                         headers={"Host": host, "X-Claude-Rotate": "1"})
            try:
                codes.append(urllib.request.urlopen(req).status)
            except urllib.error.HTTPError as e:
                codes.append(e.code)
            if len(codes) == 1:
                assert not r.refreshing()
    finally:
        server.shutdown()
        server.server_close()

    assert codes == [403, 200 if method == "GET" else 202]
