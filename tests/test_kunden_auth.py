"""Tests for Kunden-Modus auth (auth.py, kind KUNDE).

ss.php is monkeypatched — no live requests. Deliberately never imports ``app``
(importing it triggers live Supabase reads). Focus is the security-critical
behaviour: extract exactly the Kundennummer, never the password hash; fail
closed on anything unexpected; a failed re-auth never leaves the previous
customer bound; the binding is a bearer token with a TTL.

ALL sample data here is FABRICATED. A real ss.php dump carries a live password
hash and salt — it must never enter this repo (see docs/kunden-auth-plan.md).
"""

import common as _  # noqa: F401  (adds repo root to sys.path)

import time

import auth as ta

# --- fixtures ----------------------------------------------------------------

# FABRICATED ss.php dump. Shape copied from the real endpoint, values invented:
# the fields we need plus the ones that must NEVER be picked up (internal
# address id, password hash, salt).
DUMP_EINGELOGGT = """<pre>Array
(
    [LIC_RECHTE] => 1
    [SESSION_ADRID] => 100001
    [SESSION_ADRKUNDENNR] => 999999999
    [SESSION_ADRTYPE] => K
    [SESSION_ADRNAME] => Musterfrau
    [SESSION_ADREMAIL] => erika.musterfrau@example.invalid
    [SESSION_ADRPASSWORT] => 1111111111111111111111111111111111111111
    [SESSION_ADRSALT] => 2222222222222222222222222222222222222222
)
</pre>"""

# Unknown or fresh PHPSESSID. Verified live 2026-07-29: ss.php answers a
# cookie-less request with exactly this, 21 bytes. This is the fail-closed case —
# a forged or expired token produces no SESSION_ADRKUNDENNR and binds nothing.
DUMP_ANONYM = """<pre>Array
(
)
</pre>"""

# An anonymous session that has actually BROWSED the site. Also verified live
# 2026-07-29: 175 keys / 4843 bytes, all of them server-set (CMS licence flags,
# static SQL constants) — no user-supplied input reached it under four probe
# vectors, and no SESSION_ADR* keys while logged out. FABRICATED here, but the
# shape is faithful, including the nested sub-array: real dumps do nest, which is
# what made the old `^\\s*` indent anchor unsafe.
DUMP_ANONYM_BROWSING = """<pre>Array
(
    [SQLWHERELISTREISEN] => REIKATID not in (0,0,0)
    [LIC_RECHTE] => 1
    [LIC_MERKZETTEL] => 1
    [SOME_GROUP] => Array
        (
            [NESTED_KEY] => 0
        )
    [COOKIE_OK] => 1
)
</pre>"""

# Valid-shaped PHP session id (fabricated).
SID = "abcdef0123456789abcdef0123"


class _FakeResp:
    def __init__(self, body: str, status: int = 200):
        self.content = body.encode("ISO-8859-1")
        self.status_code = status


def _patch_get(monkeypatch, resp=None, exc=None, spy=None):
    def fake_get(url, cookies=None, headers=None, timeout=None, allow_redirects=None):
        if spy is not None:
            spy.update(
                url=url,
                cookies=cookies,
                headers=headers,
                timeout=timeout,
                allow_redirects=allow_redirects,
            )
        if exc is not None:
            raise exc
        return resp

    monkeypatch.setattr(ta.requests, "get", fake_get)


# --- extraction --------------------------------------------------------------


def test_extract_picks_kundennr_not_id_or_hash():
    kid = ta.extract_id(ta.KUNDE, DUMP_EINGELOGGT)
    assert kid == "999999999"
    # never the internal address id or the password hash/salt
    assert kid != "100001"
    assert "1111111111" not in kid
    assert "2222222222" not in kid


def test_extract_empty_dump_is_blank():
    assert ta.extract_id(ta.KUNDE, DUMP_ANONYM) == ""


def test_extract_blank_for_a_populated_anonymous_session():
    """A browsing anonymous session is full of keys — none of them ours.

    The empty-dump case above is only what an UNKNOWN token returns; a session
    that has browsed carries ~175 server-set keys. Fail-closed has to hold for
    both, and this one also exercises the nested sub-array.
    """
    assert ta.extract_id(ta.KUNDE, DUMP_ANONYM_BROWSING) == ""


def test_extract_garbage_is_blank():
    assert ta.extract_id(ta.KUNDE, "nonsense without the key") == ""


def test_extract_rejects_ambiguous_dump():
    """Two SESSION_ADRKUNDENNR lines = shadowing attempt, not a coin flip.

    print_r emits session values raw, so a field serialised before the real key
    (or anything echoed above the <pre>) could smuggle in a second one and bind
    us to another customer's Kundennummer.
    """
    shadowed = DUMP_EINGELOGGT.replace(
        "    [LIC_RECHTE] => 1",
        "    [LIC_RECHTE] => 1\n    [SESSION_ADRKUNDENNR] => 111111",
    )
    assert ta.extract_id(ta.KUNDE, shadowed) == ""


# --- verify (fail closed) ----------------------------------------------------


def test_verify_returns_kundennr_when_logged_in(monkeypatch):
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_EINGELOGGT))
    assert ta.verify_session(ta.KUNDE, SID) == "999999999"


def test_verify_forwards_token_as_cookie_with_browser_ua(monkeypatch):
    """The token rides as a PHPSESSID cookie; the UA must not say python-requests."""
    spy = {}
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_EINGELOGGT), spy=spy)
    ta.verify_session(ta.KUNDE, SID)
    assert spy["cookies"] == {"PHPSESSID": SID}
    assert "Mozilla" in spy["headers"]["User-Agent"]
    # Never follow redirects: a dict-passed cookie gets domain="", which matches
    # EVERY host, so a 3xx would hand this password-grade token to the redirect
    # target (cleartext on an http hop) and let it feed extract_kundennr.
    assert spy["allow_redirects"] is False

    # A forwarded customer UA wins (needed if the PHP session is UA-bound).
    ta.verify_session(ta.KUNDE, SID, "CustomerBrowser/1.0")
    assert spy["headers"]["User-Agent"] == "CustomerBrowser/1.0"


def test_verify_rejects_malformed_token_without_calling_ss(monkeypatch):
    """Bad token shapes never reach an outbound Cookie header."""
    called = {"n": 0}

    def fake_get(*a, **kw):
        called["n"] += 1
        return _FakeResp(DUMP_EINGELOGGT)

    monkeypatch.setattr(ta.requests, "get", fake_get)

    for bad in ("", "short", "bad\r\nInjected: header", "has spaces here!!", None, 123):
        assert ta.verify_session(ta.KUNDE, bad) is None
    assert called["n"] == 0


def test_verify_none_when_anonymous(monkeypatch):
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_ANONYM))
    assert ta.verify_session(ta.KUNDE, SID) is None


def test_verify_none_on_non_200(monkeypatch):
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_EINGELOGGT, status=500))
    assert ta.verify_session(ta.KUNDE, SID) is None


def test_verify_none_on_exception(monkeypatch):
    _patch_get(monkeypatch, exc=RuntimeError("boom"))
    assert ta.verify_session(ta.KUNDE, SID) is None


# --- which ss.php (origin → host map) ----------------------------------------


def test_verify_defaults_to_production_ss_php(monkeypatch):
    """No origin at all → production. This is the pre-map behaviour, unchanged."""
    spy = {}
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_EINGELOGGT), spy=spy)
    ta.verify_session(ta.KUNDE, SID)
    assert spy["url"] == ta.SS_URL


def test_verify_uses_the_dev_ss_php_for_the_dev_origin(monkeypatch):
    """The 2026-07-30 regression: a dev-host session verified against production.

    A PHP session lives in exactly one host's store, and PHPSESSID cannot cross
    registrable domains, so replaying a leon.chamdev.tourone.de token against
    chamaeleon-reisen.de always came back empty — Kunden-Modus was unreachable
    for anyone testing on the dev host.
    """
    spy = {}
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_EINGELOGGT), spy=spy)
    kid = ta.verify_session(ta.KUNDE, 
        SID, "", "https://leon.chamdev.tourone.de"
    )
    assert spy["url"] == "https://leon.chamdev.tourone.de/ss.php"
    assert kid == "999999999"


def test_unknown_origin_verifies_against_production(monkeypatch):
    """Origin is client-controlled: a key into the table, never the URL.

    If an attacker could name the host, they would point verification at an
    ss.php they control and mint any Kundennummer they like. Anything not in the
    table — including a lookalike host and an http:// downgrade of a known one —
    must fall back to production, where their token means nothing.
    """
    spy = {}
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_EINGELOGGT), spy=spy)
    for rogue in (
        "https://evil.example",
        "https://leon.chamdev.tourone.de.evil.example",
        "http://leon.chamdev.tourone.de",
        "https://www.chamaeleon-reisen.de.evil.example",
        "",
        None,
        123,
        ["https://leon.chamdev.tourone.de"],
    ):
        ta.verify_session(ta.KUNDE, SID, "", rogue)
        assert spy["url"] == ta.SS_URL, rogue


def test_ss_url_map_is_https_only():
    """The token is password-grade — no mapping may put it on an http hop."""
    assert ta.SS_URLS, "map must not be empty"
    for origin, url in ta.SS_URLS.items():
        assert origin.startswith("https://"), origin
        assert url.startswith("https://"), url
        assert url.endswith("/ss.php"), url


def test_bare_domain_maps_to_www_directly():
    """chamaeleon-reisen.de 301s to www, and the replay refuses redirects."""
    assert ta.ss_url_for_origin(ta.KUNDE, "https://chamaeleon-reisen.de") == ta.SS_URL


def test_agentur_origins_are_not_in_the_map():
    """Agentur- and Kunden-Modus are mutually exclusive, so a binding made from
    an agentur origin could never be read. Absent on purpose, not by oversight."""
    for origin in ta.SS_URLS:
        assert "agt." not in origin, origin


def test_authenticate_passes_the_origin_to_verify(monkeypatch):
    """The wiring, not just the helper: the route's Origin must reach the map."""
    spy = {}
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_EINGELOGGT), spy=spy)
    ta.unbind(ta.KUNDE, "s-origin")
    authenticated, sid = ta.authenticate(ta.KUNDE, 
        {"session_id": "s-origin", "phpsessid": SID},
        "",
        "https://leon.chamdev.tourone.de",
    )
    assert spy["url"] == "https://leon.chamdev.tourone.de/ss.php"
    assert (authenticated, sid) == (True, "s-origin")
    assert ta.resolve(ta.KUNDE, "s-origin") == "999999999"
    ta.unbind(ta.KUNDE, "s-origin")


# --- binding (session_id as bearer token) ------------------------------------


def test_bind_and_resolve_roundtrip():
    ta.bind(ta.KUNDE, "sess-abc", "999999999")
    assert ta.resolve(ta.KUNDE, "sess-abc") == "999999999"


def test_resolve_unknown_session_is_none():
    assert ta.resolve(ta.KUNDE, "never-bound-xyz") is None


def test_resolve_empty_session_is_none():
    assert ta.resolve(ta.KUNDE, "") is None


def test_bind_ignores_empty_inputs():
    ta.bind(ta.KUNDE, "", "999999999")
    ta.bind(ta.KUNDE, "sess-empty-kid", "")
    assert ta.resolve(ta.KUNDE, "sess-empty-kid") is None


def test_resolve_drops_expired_binding():
    # Write an already-expired entry directly, then resolve must evict + return None.
    ta.KUNDE["store"]["bindings"]["sess-old"] = ("999999999", time.time() - 1)
    assert ta.resolve(ta.KUNDE, "sess-old") is None
    assert "sess-old" not in ta.KUNDE["store"]["bindings"]


def test_unbind_is_idempotent():
    ta.bind(ta.KUNDE, "sess-unbind", "999999999")
    ta.unbind(ta.KUNDE, "sess-unbind")
    ta.unbind(ta.KUNDE, "sess-unbind")  # again: must not raise
    ta.unbind(ta.KUNDE, "")
    assert ta.resolve(ta.KUNDE, "sess-unbind") is None


def test_failed_reauth_does_not_keep_previous_customer(monkeypatch):
    """Regression: shared browser — a failed re-auth must fail CLOSED.

    Customer A authenticates, logs out of the website, and person B opens the
    chat in the same browser within the 12h window, so the widget re-auths with
    the SAME stored session_id. Verification correctly fails; the binding must
    be gone, not left pointing at A.

    ponytail: mirrors the three lines /kunde/auth runs, in order, rather than
    importing app (that triggers live Supabase reads). Catches a broken unbind();
    would not catch someone deleting the unbind() CALL from app.py.
    """
    ta.bind(ta.KUNDE, "shared-browser", "999999999")
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_ANONYM))

    ta.unbind(ta.KUNDE, "shared-browser")
    kunden_id = ta.verify_session(ta.KUNDE, SID)
    if kunden_id:
        ta.bind(ta.KUNDE, "shared-browser", kunden_id)

    assert ta.resolve(ta.KUNDE, "shared-browser") is None


def test_extract_ignores_a_nested_key():
    """`^\\s*` matched any indent, so a key nested inside another value counted.

    Needs no attacker at all — a session carrying a sub-array with this key was
    enough to bind Kunden-Modus to it. Top-level print_r keys are indented by
    exactly four spaces.
    """
    nested = """<pre>Array
(
    [CART] => Array
        (
            [SESSION_ADRKUNDENNR] => 400123
        )
    [COOKIE_OK] => 1
)
</pre>"""
    assert ta.extract_id(ta.KUNDE, nested) == ""


def test_extract_ignores_an_unindented_injected_key():
    """A logged-OUT attacker with one hostile value in their own session.

    print_r emits values raw, so a newline inside one looks like a new key. With
    no real key present the exactly-one-match rule does not trip. Anchoring the
    indent does not close this class (an injection can include four spaces too —
    see the module comment and spec §8), but it does close the unindented form.
    """
    hostile = """<pre>Array
(
    [LASTSEARCH] => Kenia
[SESSION_ADRKUNDENNR] => 999999999
)
</pre>"""
    assert ta.extract_id(ta.KUNDE, hostile) == ""


def test_authenticate_runs_the_sequence_in_the_safe_order(monkeypatch):
    """The route's security properties ARE this ordering, so test it directly.

    A mutation run showed the view could clear the binding *after* ss.php, or
    call bind() instead of commit_auth, with every test still green — nothing
    exercised app.py. auth.authenticate now owns the order.
    """
    ta.bind(ta.KUNDE, "order-check", "999999999")
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_ANONYM))

    # Anonymous re-auth: the previous customer must be gone, not merely not-added.
    body = {"session_id": "order-check", "phpsessid": SID}
    authenticated, session_id = ta.authenticate(ta.KUNDE, body)
    assert authenticated is False
    assert session_id == "order-check"
    assert ta.resolve(ta.KUNDE, "order-check") is None

    # Logged in: binds.
    _patch_get(monkeypatch, resp=_FakeResp(DUMP_EINGELOGGT))
    authenticated, _ = ta.authenticate(ta.KUNDE, body)
    assert authenticated is True
    assert ta.resolve(ta.KUNDE, "order-check") == "999999999"

    # A missing/malformed phpsessid is the documented way to log OUT, and it must
    # still clear the binding rather than leave the last customer in place.
    authenticated, _ = ta.authenticate(ta.KUNDE, {"session_id": "order-check"})
    assert authenticated is False
    assert ta.resolve(ta.KUNDE, "order-check") is None

    # No usable session_id -> caller 400s, and nothing was touched.
    for body in ({}, {"session_id": ""}, {"session_id": 123}, {"session_id": None}):
        assert ta.authenticate(ta.KUNDE, body) == (False, None)


def test_binding_is_cleared_before_ss_php_is_called(monkeypatch):
    """The clear must happen BEFORE verification, not merely before the commit.

    Checking only the end state is not enough — a mutation that moves
    ``begin_auth`` after ``verify`` passes every outcome assertion, because the
    binding still ends up correct. What it breaks is the ~8s window *during* the
    ss.php call: the previous customer stays resolvable the whole time, so any
    /chat/stream in that window is served their bookings. So assert the ordering
    where it is observable — from inside verification.
    """
    seen = {}

    def spy_verify(kind, phpsessid, user_agent="", origin=""):
        seen["binding_during_verify"] = ta.resolve(ta.KUNDE, "clear-first")
        return "999999999"

    monkeypatch.setattr(ta, "verify_session", spy_verify)
    ta.bind(ta.KUNDE, "clear-first", "111111")

    ta.authenticate(ta.KUNDE, {"session_id": "clear-first", "phpsessid": SID})

    assert seen["binding_during_verify"] is None, (
        "the previous customer was still bound while ss.php was being called"
    )
    assert ta.resolve(ta.KUNDE, "clear-first") == "999999999"


def test_authenticate_settles_the_inflight_entry_even_if_verify_raises(monkeypatch):
    """`_inflight` claims it never accumulates — make that structural."""

    def boom(*a, **kw):
        raise RuntimeError("greenlet died")

    monkeypatch.setattr(ta, "verify_session", boom)
    try:
        ta.authenticate(ta.KUNDE, {"session_id": "inflight-leak"})
    except RuntimeError:
        pass
    assert "inflight-leak" not in ta.KUNDE["store"]["inflight"]


def test_read_capped_body_refuses_an_oversized_body():
    """Unbounded get_data() peaked at ~3x the body size (80 MB -> 242 MB).

    One gevent worker with 1000 connections also proxies the whole website, so
    concurrent large POSTs here would OOM the process and take the site down.
    """

    class _Req:
        def __init__(self, payload: bytes, declare_length=True):
            self.content_length = len(payload) if declare_length else None
            self._payload = payload

        @property
        def stream(self):
            import io

            return io.BytesIO(self._payload)

    small = b'{"session_id": "s"}'
    assert ta.read_capped_body(_Req(small)) == small.decode()
    # declared oversize -> not read at all
    assert ta.read_capped_body(_Req(b"x" * (ta.AUTH_BODY_MAX_BYTES + 1))) == ""
    # chunked (no content_length) -> bounded by the read itself
    big = _Req(b"x" * (ta.AUTH_BODY_MAX_BYTES + 1), declare_length=False)
    assert ta.read_capped_body(big) == ""


def test_coerce_json_body_recovers_form_encodings():
    """sendBeacon/URLSearchParams post form-encoded; losing session_id there
    would 400 before the unbind and leave the previous customer bound."""
    assert ta.coerce_json_body(None, "session_id=S1&phpsessid=abc") == {
        "session_id": "S1",
        "phpsessid": "abc",
    }


def test_superseded_auth_cannot_resurrect_the_previous_customer():
    """Regression: the unbind → verify → bind sequence is not atomic.

    gunicorn runs -k gevent with 1000 worker-connections, so the ss.php call
    yields and two /kunde/auth calls for the SAME stored session_id interleave:

      A (logged in)  begins, ss.php stalls
      B (logged out) begins and finishes  → correctly no binding
      A resumes and writes its bind       → B now resolves to A

    B was told authenticated=False and would still have been served A's Buchungen
    and Zahlstand. The generation token makes the newest auth win instead.
    """
    sid = "shared-browser-race"
    gen_a = ta.begin_auth(ta.KUNDE, sid)
    gen_b = ta.begin_auth(ta.KUNDE, sid)

    assert ta.commit_auth(ta.KUNDE, sid, "", gen_b) is True  # B: anonymous, nothing bound
    assert ta.commit_auth(ta.KUNDE, sid, "111111", gen_a) is False  # A: too late, discarded
    assert ta.resolve(ta.KUNDE, sid) is None


def test_unbind_cancels_an_auth_in_flight():
    """A 429 (or any unbind) must also void an auth still waiting on ss.php."""
    sid = "nat-victim-race"
    gen = ta.begin_auth(ta.KUNDE, sid)
    ta.unbind(ta.KUNDE, sid)  # rate_limit._on_rate_limit path — the view never runs
    assert ta.commit_auth(ta.KUNDE, sid, "999999999", gen) is False
    assert ta.resolve(ta.KUNDE, sid) is None


def test_begin_auth_clears_the_binding_immediately():
    """Not only on commit: the clear has to happen before ss.php is called."""
    ta.bind(ta.KUNDE, "sess-begin", "999999999")
    ta.begin_auth(ta.KUNDE, "sess-begin")
    assert ta.resolve(ta.KUNDE, "sess-begin") is None


def test_extract_rejects_values_that_are_not_kundennummern():
    """parse_kunden_id's allowlist is not an identity check.

    A nested print_r value renders as the literal "Array"; a logged-in
    non-customer session can carry "0". Both clear [A-Za-z0-9_-]{1,32} and would
    otherwise be bound and sent to TourOne with our bearer token.
    """
    for bad in ("Array", "0", "abc", "K"):
        dump = DUMP_EINGELOGGT.replace("999999999", bad)
        assert ta.extract_id(ta.KUNDE, dump) == "", bad
    # the real shape still works
    assert ta.extract_id(ta.KUNDE, DUMP_EINGELOGGT) == "999999999"


def test_phpsessid_regex_rejects_a_trailing_newline(monkeypatch):
    """Python's `$` matches before a trailing \\n — the anchor must be \\Z.

    Otherwise the token reaches requests verbatim and the documented "no CR/LF
    gets near an outbound request" guarantee is only held by accident, further
    down, by http.client refusing the header.
    """
    called = {"n": 0}

    def fake_get(*a, **kw):
        called["n"] += 1
        return _FakeResp(DUMP_EINGELOGGT)

    monkeypatch.setattr(ta.requests, "get", fake_get)

    assert ta.verify_session(ta.KUNDE, SID + "\n") is None
    assert called["n"] == 0


def test_coerce_json_body_recovers_a_text_plain_body():
    """fetch() without an explicit Content-Type sends text/plain.

    Flask's get_json then returns None. If that lost the session_id, /kunde/auth
    would 400 before clearing the binding and leave the previous customer bound —
    a Content-Type header must never be a security control.
    """
    assert ta.coerce_json_body({"session_id": "s"}, "") == {"session_id": "s"}
    assert ta.coerce_json_body(None, '{"session_id": "s"}') == {"session_id": "s"}
    # top-level non-objects would make .get() raise an unauthenticated 500
    for hostile in ("[1,2]", '"hello"', "123", "not json at all", ""):
        assert ta.coerce_json_body(None, hostile) == {}


def test_rate_limited_auth_still_clears_the_binding(monkeypatch):
    """Regression: a 429 on /kunde/auth must NOT fail open.

    flask-limiter rejects in before_request, so the view body — and with it the
    unbind() call — never runs. Without the handler-side unbind, anyone sharing
    the victim's egress IP (office/hotel NAT) could burn the hourly budget on
    purpose and guarantee every re-auth from that IP keeps the previous customer
    bound. Verified against the real rate_limit module, no app import.
    """
    import json

    from flask import Flask
    from flask_limiter import Limiter, RateLimitExceeded
    from flask_limiter.util import get_remote_address

    import rate_limit

    app = Flask(__name__)
    limiter = Limiter(
        key_func=get_remote_address,
        app=app,
        default_limits=[],
        storage_uri="memory://",
        enabled=True,
    )
    app.register_error_handler(RateLimitExceeded, rate_limit._on_rate_limit)

    @app.route("/kunde/auth", methods=["POST"])
    @limiter.limit("1 per hour")
    def kunde_auth():  # noqa: D401 — endpoint name must match AUTH_ENDPOINT
        return {"authenticated": False}

    assert kunde_auth.__name__ == rate_limit.AUTH_ENDPOINT

    ta.bind(ta.KUNDE, "nat-victim", "123456")
    client = app.test_client()
    client.post("/kunde/auth", json={"session_id": "burn"})  # uses up the budget
    resp = client.post("/kunde/auth", json={"session_id": "nat-victim"})

    assert resp.status_code == 429
    assert resp.mimetype == "application/json"
    assert json.loads(resp.data) == {"authenticated": False}
    # the whole point: the binding is gone even though the view never ran
    assert ta.resolve(ta.KUNDE, "nat-victim") is None

    # ...and it must still hold when the widget posts JSON as text/plain (the
    # usual way to dodge the CORS preflight). get_json returns None there, so
    # without coerce_json_body the 429 handler loses the session_id and the
    # rejection silently fails OPEN — the exact hole this handler exists to close.
    ta.bind(ta.KUNDE, "nat-victim-textplain", "123456")
    resp = client.post(
        "/kunde/auth",
        data=json.dumps({"session_id": "nat-victim-textplain"}),
        content_type="text/plain;charset=UTF-8",
    )
    assert resp.status_code == 429
    assert ta.resolve(ta.KUNDE, "nat-victim-textplain") is None
