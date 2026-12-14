"""Leon-Token (token_auth) und sein Vorrang in /chat/stream (auth.identity_from)."""

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

import auth
import token_auth

LIVE, ABNAHME = token_auth.ISSUER_KEY_FILES


LIVE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ABNAHME_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setattr(
        token_auth, "PUBLIC_KEYS",
        {LIVE: LIVE_KEY.public_key(), ABNAHME: ABNAHME_KEY.public_key()},
    )


def make_token(key=LIVE_KEY, **overrides):
    now = int(time.time())
    claims = {
        "iss": LIVE, "aud": "leon", "sub": "u1", "iat": now, "nbf": now,
        "exp": now + 600, "jti": "j1", "typ": "kunde",
        "to2AdrId": "123456", "kundennummer": "999",
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256")


def test_gueltiges_kunden_token():
    assert token_auth.identity(auth.KUNDE, make_token()) == "123456"


def test_expedient_token_liefert_agenturnummer():
    t = make_token(typ="expedient", to2AdrId=None, to2AgenturNr=4711, to2ExpedientId="9")
    assert token_auth.identity(auth.AGENTUR, t) == "4711"
    assert token_auth.identity(auth.KUNDE, t) is None


def test_abnahme_token_mit_abnahme_schluessel():
    assert token_auth.identity(auth.KUNDE, make_token(ABNAHME_KEY, iss=ABNAHME)) == "123456"


@pytest.mark.parametrize(
    "token",
    [
        make_token(exp=int(time.time()) - 120),           # abgelaufen
        make_token(nbf=int(time.time()) + 600),           # noch nicht gültig
        make_token(aud="andere"),
        make_token(iss="https://evil.example"),
        make_token(ABNAHME_KEY),                          # Live-iss, abnahme-Schlüssel
        make_token(LIVE_KEY, iss=ABNAHME),                # nicht austauschbar
        make_token(jti=None),
        make_token(to2AdrId="0"),
        make_token(to2AdrId="12a"),
        jwt.encode({"iss": LIVE, "aud": "leon", "typ": "kunde", "to2AdrId": "1"}, "x", algorithm="HS256"),
        "kein.jwt.token",
        "x" * 5000,
    ],
)
def test_ungueltig_ist_anonym(token):
    assert token_auth.identity(auth.KUNDE, token) is None


def test_token_vorrang_vor_der_bindung():
    """Gültig gewinnt, ungültig ist anonym ohne Rückfall, ohne Token gilt die Bindung."""
    auth.bind(auth.KUNDE, "s-vorrang", "555555")
    try:
        assert auth.identity_from(auth.KUNDE, make_token(), "s-vorrang") == "123456"
        assert auth.identity_from(auth.KUNDE, "kaputt", "s-vorrang") == ""
        assert auth.identity_from(auth.KUNDE, "", "s-vorrang") == "555555"
        assert auth.identity_from(auth.KUNDE, None, "s-unbekannt") == ""
    finally:
        auth.unbind(auth.KUNDE, "s-vorrang")


def test_auth_route_bindet_nie_ein_token(monkeypatch):
    """/kunde/auth ist nur der TO2-Weg: ein Token im Body zählt dort nicht."""
    monkeypatch.setattr(auth, "verify_session", lambda *a, **k: None)
    ok, sid = auth.authenticate(auth.KUNDE, {"session_id": "s-tok-1", "token": make_token()})
    assert (ok, sid) == (False, "s-tok-1")
    assert auth.resolve(auth.KUNDE, "s-tok-1") is None


def test_auth_route_bindet_weiter_ss_php(monkeypatch):
    monkeypatch.setattr(auth, "verify_session", lambda *a, **k: "555555")
    ok, _ = auth.authenticate(
        auth.KUNDE, {"session_id": "s-tok-2", "phpsessid": "a" * 26, "token": make_token()}
    )
    assert ok
    assert auth.resolve(auth.KUNDE, "s-tok-2") == "555555"
