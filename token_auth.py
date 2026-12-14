"""Leon-Token: die Website-Anmeldung als signiertes JWT von TO3.

Das Widget holt vor jeder Nachricht per ``fetch('/sso/leon-token')`` (gleiche
Origin wie die Seite) ein RS256-JWT und schickt es im ``/chat/stream``-Body als
Feld ``token``. Wir prüfen es mit dem öffentlichen Schlüssel der ausstellenden
Umgebung und lesen genau ein Feld. Gebunden wird es nie: ``/kunde/auth`` und
``/agentur/auth`` sind nur noch der TO2-Weg (PHPSESSID über ss.php).
Regeln (TO3), umgesetzt in ``auth.identity_from``:

* gültiges Token hat Vorrang vor der Bindung aus ss.php,
* ungültiges oder abgelaufenes Token = anonym, KEIN Rückfall,
* kein Token = übergangsweise die Bindung.

Schlüsselwahl über ``iss`` aus einer festen Tabelle. Die Tokens der beiden
Umgebungen sind nicht austauschbar, also nie einen Schlüssel für beide. Beide
Umgebungen gelten auf diesem einen Backend (Entscheidung 2026-12-10), ohne
Abgleich mit der Origin. Öffentliche Schlüssel sind nicht geheim und liegen im
Repo unter ``keys/``; fehlt eine Datei, ist die Umgebung einfach unbekannt.
"""

from pathlib import Path

import jwt
from cryptography.hazmat.primitives.serialization import load_pem_public_key

KEYS_DIR = Path(__file__).parent / "keys"

ISSUER_KEY_FILES = {
    "https://www.chamaeleon-reisen.de": "leon-live.pem",
    "https://to3-abnahme.tourone.de": "leon-abnahme.pem",
}


def _load_keys() -> dict:
    keys = {}
    for iss, name in ISSUER_KEY_FILES.items():
        path = KEYS_DIR / name
        if path.is_file():
            keys[iss] = load_pem_public_key(path.read_bytes())
        else:
            print(f"[token_auth] {name} fehlt, Tokens von {iss} gelten als anonym")
    return keys


# iss -> geparster Schlüssel (einmal beim Import). Tests ersetzen das per monkeypatch.
PUBLIC_KEYS = _load_keys()

AUDIENCE = "leon"
REQUIRED_CLAIMS = ["iss", "aud", "sub", "iat", "nbf", "exp", "jti", "typ"]
# Uhrenabweichung zwischen TO3 und Railway.
LEEWAY_SECONDS = 30
# Ein RS256-JWT mit diesen Feldern ist weit unter 2 KB.
MAX_TOKEN_LENGTH = 4096


def has_token(token) -> bool:
    """Ob überhaupt ein Token mitkam. '' heißt: /sso/leon-token gab 204."""
    return isinstance(token, str) and token != ""


def identity(kind: dict, token) -> str | None:
    """Die geprüfte Identität für diese Art, oder ``None``. Wirft nie.

    ``kind`` ist ``auth.KUNDE`` oder ``auth.AGENTUR`` (``token_typ``,
    ``token_claim``, ``token_value_re``). Ein Token des falschen Typs ist
    anonym, kein Fehler. Token und Claims werden nie geloggt.
    """
    if not has_token(token) or len(token) > MAX_TOKEN_LENGTH:
        return None
    try:
        # Nur um den Schlüssel zu wählen; geprüft wird iss danach mit Signatur.
        iss = jwt.decode(token, options={"verify_signature": False}).get("iss")
        key = PUBLIC_KEYS.get(iss)
        if key is None:
            print(f"[{kind['label']}] Token: unbekannter iss")
            return None
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=AUDIENCE,
            issuer=iss,
            leeway=LEEWAY_SECONDS,
            options={"require": REQUIRED_CLAIMS},
        )
    except Exception as e:
        print(f"[{kind['label']}] Token abgelehnt: {type(e).__name__}")
        return None
    if claims.get("typ") != kind["token_typ"]:
        return None
    value = claims.get(kind["token_claim"])
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not kind["token_value_re"].match(value):
        return None
    return value
