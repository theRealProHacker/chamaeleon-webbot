"""Kunden- und Agentur-Modus auth: verify a website login server-side.

The chat widget can no longer assert *who* is chatting. It reads its own
``PHPSESSID`` via ``document.cookie`` (same-origin to the page) and forwards the
value in the ``/kunde/auth`` or ``/agentur/auth`` body; the server replays it
against that host's ``ss.php``, reads exactly one session key and binds the
identity to the chat ``session_id``. Thereafter ``session_id`` is the bearer
token (owner decision 2026-07-28 — see ``docs/kunden-auth-plan.md``) and
``/chat/stream`` derives the identity from the binding, never from the body.

Our API is a DIFFERENT ORIGIN from the website, so the browser never attaches
the session cookie on its own — the value has to be forwarded explicitly.

Two identity kinds, each a plain dict (:data:`KUNDE`, :data:`AGENTUR`) passed as
the first argument to every function here:

* Kunde — MeinChamäleon on www, ``SESSION_ADRKUNDENNR``.
* Agentur — www/mein-reisebuero (agt.* gibt es seit 01.12.2026 nicht mehr),
  ``SESSION_AGTNR``.

    POST /kunde/auth   {session_id, phpsessid}  → authenticate(KUNDE, …)
    POST /agentur/auth {session_id, phpsessid}  → authenticate(AGENTUR, …)
      │
      ├─ begin_auth(kind, session_id)  ← ALWAYS first: a failed re-auth must
      │                                  never leave the previous identity bound.
      │                                  Returns a generation token.
      ├─ verify_session(kind, phpsessid, ua, origin) ──► ss.php ──► key
      │       └─ bad shape / network / non-200 / no key → None (fail closed)
      └─ commit_auth(kind, session_id, identity, generation)
              └─ writes ONLY if no newer auth (or unbind) intervened, so a slow
                 call cannot resurrect an identity a later one already cleared

``bind()`` is the unconditional primitive and is NOT what the routes use.

The forwarded ``PHPSESSID`` is a password-grade credential: ``ss.php`` dumps the
whole session — password hash, salt, full PII, and for agencies also IBAN,
USt-IdNr and a plaintext password in ``SESSION_AGTBEZ`` — to anyone holding it.
It is used for exactly one call, never logged, never stored, never returned.
Exactly one field is read, the body is never logged (not even on error), and no
real dump may ever be committed as a test fixture.

Agentur transport was proven end to end on agt.* (C1 2026-08-03, C2
2026-08-04). Since agt.* is gone (01.12.2026) the Agentur replay goes to www's
ss.php, which is unproven; the Leon-Token (``token_auth``) is the real path.
"""

import json
import re
from urllib.parse import parse_qs

import requests

import session_binding
import token_auth

# MeinChamäleon session-introspection endpoint. With the customer's session
# cookies it returns their session (incl. SESSION_ADRKUNDENNR); without → empty.
SS_URL = "https://www.chamaeleon-reisen.de/ss.php"

# Which ss.php to replay the token against, keyed by the browser's Origin.
#
# A PHP session lives in ONE host's session store, and the PHPSESSID cookie is
# host-only (`path=/`, no `Domain`) — a token from leon.chamdev.tourone.de or agt
# is meaningless to www's ss.php. A replay against the wrong host does not fail
# loudly: it returns 200 with an EMPTY session, i.e. "not logged in" (spec §8).
#
# The Origin header is CLIENT-CONTROLLED, so it may only ever be a KEY into these
# tables, never the URL itself — otherwise an attacker points verification at an
# ss.php they control and mints any identity they like. All values are https: the
# token is password-grade, so an http mapping would put it on the wire in
# cleartext.
#
# The two tables stay SEPARATE even though both now point at www's ss.php: the
# Agentur table deliberately lists only production, no dev hosts. Kunden- and
# Agentur-Modus are mutually exclusive (``app.py`` forces ``kunden_id = ""`` on
# agentur requests), and each kind reads only its own session key.
#
# Trade-off accepted (owner, 2026-07-30): a login on a dev host becomes a valid
# auth path for the production chat, because the dev widget talks to the
# production backend. Keep in sync with the CORS origins in ``app.py``.
SS_URLS = {
    "https://www.chamaeleon-reisen.de": SS_URL,
    # Bare domain 301s to www; mapped straight to the target because the replay
    # runs with allow_redirects=False and would otherwise fail on the 301.
    "https://chamaeleon-reisen.de": SS_URL,
    "https://leon.chamdev.tourone.de": "https://leon.chamdev.tourone.de/ss.php",
    "https://chamdev.tourone.de": "https://chamdev.tourone.de/ss.php",
}

# Agenturbereich seit 01.12.2026 auf www (/mein-reisebuero), agt.* gibt es nicht
# mehr: nur die Produktions-Origins aus SS_URLS, keine Dev-Hosts. Ob www's
# ss.php SESSION_AGTNR liefert, ist ungeprüft; sonst "anonym" (fail closed).
SS_URLS_AGENTUR = {o: u for o, u in SS_URLS.items() if u == SS_URL}

# ss.php wartet, solange die Website in derselben PHP-Session noch Seiten lädt
# (gemessen 28.12.2026: 5 bis 8,4 s). Mit 8 s brach das oft kurz vor der Antwort
# ab und der Kunde blieb anonym. Länger warten kostet ihn nichts: das Widget
# wartet höchstens 5 s auf /kunde/auth, die Bindung entsteht danach trotzdem.
TIMEOUT = 30

# Hard cap on how much of an auth body we will read. See read_capped_body.
AUTH_BODY_MAX_BYTES = 8 * 1024

# A datacenter IP announcing "python-requests" is a trivial filter target, so the
# replay looks like a browser. Overridden with the user's own UA when one is
# forwarded — that is also what makes the replay work if the PHP session turns
# out to be UA-bound (condition C2 — see docs/kunden-auth-spec.md).
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# PHP session ids are alphanumeric (plus , and - at 6 bits/char). Validate before
# the value reaches a Cookie header: a token with CR/LF in it has no business
# getting near an outbound request.
#
# \A...\Z, NOT ^...$: Python's $ also matches immediately before a trailing
# newline, so "abcdef0123456789\n" would pass and requests would build the header
# verbatim.
_PHPSESSID_RE = re.compile(r"\A[A-Za-z0-9,-]{16,128}\Z")

# Binding lifetime. session_id is the bearer token; the TTL bounds how long a
# LIFTED token stays usable and how long a logged-out user stays authed in an
# already-open chat.
#
# "Lifted", not "guessed" — measured 2026-07-29 (docs/kunden-auth-plan.md): the
# Math.random() session_id carries ≈ 71.87 bits; a 100k-IP botnet at the rate
# limit needs ~1e8 YEARS to hit any one of 100 bound sessions. Do NOT spend
# effort hardening the generator. The real exposure is where the token is STORED
# and COPIED: it is the Supabase log key, it lives in localStorage on a page with
# third-party tags, and dashboard.py serves it.
#
# 12h is the same NUMBER as db_logging.SESSION_MESSAGE_EXPIRY_SECONDS but not the
# same CLOCK: this TTL is absolute from commit_auth and never refreshed by use, so
# a user who authenticates at 08:00 drops out of the mode at 20:00 mid-chat.
# Making it roll on resolve() would also extend a lifted token's life — an open
# question, not an oversight.
#
# Accepted (eng review 2026-07-28): logging out of the website does NOT end the
# mode in an already-open chat tab, for up to 12h.
#
# CAVEAT — the fail-closed guarantee is CLIENT-TRIGGERED. unbind() runs only
# inside the auth routes, so "a fresh chat open fails closed" holds ONLY IF the
# widget calls the auth route on every open, INCLUDING when it finds no
# PHPSESSID. Hard requirement in docs/kunden-auth-spec.md §5(a).
BINDING_TTL = 12 * 60 * 60

# Its own constant, not a reuse of BINDING_TTL (D-A4): an agency counter is a
# shared workstation with staff turnover; a customer's own browser is not.
AGENTUR_BINDING_TTL = 12 * 60 * 60


def _key_re(key: str) -> re.Pattern:
    """print_r line for one top-level session key, e.g. ``    [KEY] => 123``.

    Bracket-anchored on the FULL key: the agency session also carries
    SESSION_AGTALTAGTNR, SESSION_AGTNEUAGTNR and others *ending* in AGTNR, and
    SESSION_ADRID is not the Kundennummer. A suffix match binds the wrong id.

    Indent is EXACTLY four spaces, not \\s*: print_r indents the outer array's
    keys by four and everything deeper by more, so ``^\\s*`` would also match a
    key nested inside another value (e.g. a ``[CART] => Array`` sub-array).

    ⚠ RESIDUAL, NOT CLOSED BY THIS REGEX — docs/kunden-auth-spec.md §8. print_r
    emits values raw and unquoted, so a value containing
    "\\n    [KEY] => <victim>\\n" persisted while logged OUT binds as the victim.
    Only ss.php changes or the signed-token transport (spec §7) fix that.
    """
    return re.compile(
        rf"^ {{4}}\[{key}\][ \t]*=>[ \t]*(.+?)[ \t]*$", re.MULTILINE
    )


# Identity kinds. Plain dicts, never reassigned; each owns its binding store.
#
# value_re is deliberately stricter than "URL-safe": a print_r of a nested array
# renders as "Array", and a session that has the key but no identity renders "0".
# Both would otherwise bind the mode and go to TourOne with our bearer token.
# * Kunde: real Kundennummern are 4–12 digits.
# * Agentur: NO length floor and NO existence check against /get/agentur (owner,
#   2026-08-02) — that endpoint 500s on odd input and adds a lockout path while
#   doing nothing about print_r forgery. Only all-zeros is rejected.
#
# fallback_ss_url: an unknown Origin verifies Kunden against production, but
# Agenturen not at all — replaying a password-grade token to a host that did not
# issue it is never right, so unknown → "" → fail closed without a request.
KUNDE = {
    "label": "auth:kunde",
    "session_key": "SESSION_ADRKUNDENNR",
    "key_re": _key_re("SESSION_ADRKUNDENNR"),
    "value_re": re.compile(r"\A[0-9]{4,12}\Z"),
    "ss_urls": SS_URLS,
    "fallback_ss_url": SS_URL,
    # Leon-Token (token_auth): typ und das Feld, das als Identität gilt.
    "token_typ": "kunde",
    "token_claim": "to2AdrId",
    # to2AdrId ist nicht SESSION_ADRKUNDENNR, daher eigener, loserer Bereich.
    "token_value_re": re.compile(r"\A(?!0+\Z)[0-9]{1,20}\Z"),
    # Callable so BINDING_TTL stays the single source of truth: read at bind time.
    "store": session_binding.new_store(lambda: BINDING_TTL),
}

# Agenturnummer, aus ss.php wie aus dem Token (to2AgenturNr).
_AGENTUR_NR_RE = re.compile(r"\A(?!0+\Z)[0-9]{1,12}\Z")

AGENTUR = {
    "label": "auth:agentur",
    "session_key": "SESSION_AGTNR",
    "key_re": _key_re("SESSION_AGTNR"),
    "value_re": _AGENTUR_NR_RE,
    "ss_urls": SS_URLS_AGENTUR,
    "fallback_ss_url": "",
    "token_typ": "expedient",
    "token_claim": "to2AgenturNr",
    "token_value_re": _AGENTUR_NR_RE,
    "store": session_binding.new_store(lambda: AGENTUR_BINDING_TTL),
}


def ss_url_for_origin(kind: dict, origin) -> str:
    """The ss.php to verify against; unknown origin → the kind's fallback."""
    if not isinstance(origin, str):
        return kind["fallback_ss_url"]
    return kind["ss_urls"].get(origin.strip().rstrip("/"), kind["fallback_ss_url"])


def extract_id(kind: dict, body: str) -> str:
    """Pull the kind's session key out of an ss.php print_r dump; "" if absent.

    Reads ONLY this field — nothing else in the dump is returned, retained or
    logged.
    """
    # findall, not search: print_r emits values raw (not HTML-escaped), so a
    # field serialised BEFORE this key that itself contains "[KEY] => …" would
    # shadow the real value. Ambiguity is a failure: demand exactly one match.
    matches = kind["key_re"].findall(body)
    if len(matches) != 1:
        if len(matches) > 1:
            print(f"[{kind['label']}] ss.php dump had multiple {kind['session_key']} — rejected")
        return ""
    value = matches[0].strip()
    if not kind["value_re"].match(value):
        if value:
            print(f"[{kind['label']}] {kind['session_key']} is not a valid id — rejected")
        return ""
    return value


def verify_session(
    kind: dict, phpsessid, user_agent: str = "", origin: str = ""
) -> str | None:
    """Return the logged-in identity for this kind, or ``None``. Never raises.

    ``phpsessid`` is the value the widget read from ``document.cookie`` and
    forwarded in the body. Not logged in → empty dump → no key → ``None``. Any
    problem (token shape, unknown origin for the kind, network, non-200, unparsable) →
    ``None``, fail closed. Neither the token nor the response body is ever logged.
    """
    if not isinstance(phpsessid, str) or not _PHPSESSID_RE.match(phpsessid):
        return None
    ss_url = ss_url_for_origin(kind, origin)
    if not ss_url:
        return None
    try:
        resp = requests.get(
            ss_url,
            cookies={"PHPSESSID": phpsessid},
            headers={"User-Agent": user_agent or DEFAULT_USER_AGENT},
            timeout=TIMEOUT,
            # NEVER follow redirects. requests builds the jar via
            # cookiejar_from_dict, which sets domain="" — a blank-domain cookie
            # matches EVERY host, so a 3xx out of ss.php (WAF interstitial,
            # maintenance redirect, http:// canonicalisation) would hand this
            # password-grade token to the redirect target, in cleartext on an
            # http hop, and let that target feed extract_id.
            allow_redirects=False,
        )
    except Exception:
        # Kein Log: das Widget prüft bei jedem Seitenaufruf, eine langsame
        # Website schrieb hier sonst eine Zeile pro Aufruf (28.12.2026).
        return None
    if resp.status_code != 200:
        # 406 = Website-Firewall blockt Bot-UAs ("Mozilla/5.0", leer): kein Log.
        if resp.status_code != 406:
            print(f"[{kind['label']}] {ss_url} returned status {resp.status_code}")
        return None
    body = resp.content.decode("ISO-8859-1", errors="replace")
    return extract_id(kind, body) or None


def unbind(kind: dict, session_id: str) -> None:
    """Drop any binding for this session and cancel any auth in flight for it.

    The widget keeps the same session_id in localStorage for up to 12h, so
    without this a failed re-auth would leave the previous identity bound: on a
    shared browser (household, hotel, agency counter) the next person would be
    served someone else's bookings — the exact IDOR this module closes.

    Dropping the in-flight entry makes that hold under concurrency: a slower
    auth still waiting on ss.php can no longer commit afterwards. Also used by
    the 429 path in rate_limit.py.
    """
    session_binding.unbind(kind["store"], session_id)


def begin_auth(kind: dict, session_id: str) -> int:
    """Clear the binding and claim a generation for the auth about to run.

    The returned token must be handed to :func:`commit_auth`; that is what stops
    a slow auth from resurrecting an identity a later one already cleared.
    """
    return session_binding.begin(kind["store"], session_id)


def commit_auth(kind: dict, session_id: str, identity: str, generation: int) -> bool:
    """Write this auth's result, unless a newer auth superseded it.

    False means another auth for the same session_id started (or an unbind ran)
    while we waited on ss.php — its outcome is authoritative, ours is discarded.
    """
    return session_binding.commit(kind["store"], session_id, identity, generation)


def bind(kind: dict, session_id: str, identity: str) -> None:
    """Bind a verified identity to this session (no-op on empty inputs).

    Unconditional low-level primitive. The auth routes must NOT use this — they
    go through begin_auth/commit_auth so a superseded auth cannot overwrite a
    newer one.
    """
    session_binding.bind(kind["store"], session_id, identity)


def resolve(kind: dict, session_id: str) -> str | None:
    """Verified identity for this session, or ``None`` (never bound / expired)."""
    return session_binding.resolve(kind["store"], session_id)


def identity_from(kind: dict, token, session_id: str) -> str:
    """Die Vorrangregel in /chat/stream.

    Ein Token entscheidet allein, auch ungültig (dann anonym, kein Rückfall).
    Ohne Token übergangsweise die Bindung aus dem TO2-Weg; fällt der
    PHPSESSID-Weg weg, verschwindet nur dieser Zweig.
    """
    if token_auth.has_token(token):
        return token_auth.identity(kind, token) or ""
    return resolve(kind, session_id) or ""


def authenticate(
    kind: dict, body: dict, user_agent: str = "", origin: str = ""
) -> tuple[bool, str | None]:
    """The whole auth sequence, in the one order that is safe.

    Returns ``(authenticated, session_id)``; ``session_id`` is None when the body
    carried no usable one — the caller's cue to 400, and the only case where
    nothing had to be cleared first.

    ``origin`` is the request's ``Origin`` header, used only to pick the ss.php
    host. It comes from the request rather than the body so the widget cannot
    choose it independently of where the page actually runs.

    This lives here rather than in the view on purpose: every security property
    of the endpoint is a property of the ORDER of these calls, and nothing tests
    the view (`import app` pulls in live Supabase reads). The ``finally`` settles
    the in-flight generation even if verification blows up.

    No per-call log line: the widget authenticates on every PAGE VIEW (~70 lines
    in 4.5h from one dev host on 2026-08-04), and the normal case is False.
    """
    session_id = body.get("session_id")
    if not session_id or not isinstance(session_id, str):
        return False, None

    generation = begin_auth(kind, session_id)
    identity = ""
    try:
        # Nur der TO2-Weg. Ein Token gilt allein in /chat/stream und wird
        # hier nie gebunden: eine Bindung lebte länger als das Token.
        identity = verify_session(kind, body.get("phpsessid", ""), user_agent, origin) or ""
    finally:
        committed = commit_auth(kind, session_id, identity, generation)

    return bool(identity) and committed, session_id


def read_capped_body(req, max_bytes: int = AUTH_BODY_MAX_BYTES) -> str:
    """At most ``max_bytes`` of the raw request body, as text. Never raises.

    Bounded on purpose. Reading the body unconditionally is what lets a
    Content-Type header stop being a security control (see coerce_json_body) —
    but ``request.get_data()`` buffers the WHOLE body and decoding it peaks near
    3x its size (measured: an 80 MB body → 242 MB). ``MAX_CONTENT_LENGTH`` is
    unset and the single gevent worker also proxies the entire website, so a
    handful of concurrent large POSTs would OOM the process.

    A legitimate body is ``{"session_id": …, "phpsessid": …}`` — about 150
    bytes. The cap is fifty times that.
    """
    try:
        length = req.content_length
        if length is not None and length > max_bytes:
            return ""
        # Chunked bodies report no length, so bound the read itself and reject
        # anything that fills it rather than truncating into a half-parse.
        chunk = req.stream.read(max_bytes + 1)
        if len(chunk) > max_bytes:
            return ""
        return chunk.decode("utf-8", errors="replace")
    except Exception:
        return ""


def coerce_json_body(parsed, raw_text: str) -> dict:
    """Best-effort dict from a request body. Never raises.

    ``request.get_json(silent=True)`` returns None for ANY non-JSON media type,
    and a bare ``fetch(url, {method:'POST', body: ...})`` sends ``text/plain``.
    Losing the session_id there means the auth route 400s *before* clearing the
    binding, and the previous identity stays bound on a shared browser — a
    Content-Type header must not be a security control.

    Also normalises a top-level JSON array/string/number (``.get()`` would 500
    without unbinding) and form encodings (``sendBeacon(url, formData)``,
    ``URLSearchParams``). Multipart is not parsed.
    """
    if isinstance(parsed, dict):
        return parsed
    raw_text = raw_text or ""
    try:
        recovered = json.loads(raw_text)
        if isinstance(recovered, dict):
            return recovered
    except Exception:
        pass
    if "=" in raw_text:
        try:
            return {k: v[0] for k, v in parse_qs(raw_text, keep_blank_values=True).items()}
        except Exception:
            return {}
    return {}
