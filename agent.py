import datetime
import hashlib
import json
import os
import re
import time

import gevent
import mistune
import pytz
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.prebuilt import create_react_agent

import agent_base
from agent_base import (
    GEMINI_API_KEY,
    _vrrvorgang_from_url,
    all_sites,
    country_faq_tool_base,
    country_faq_tool_description,
    detect_recommendation_links,
    format_system_prompt,
    reise_info_tools_description,
    reiseinfo_tool_base,
    berater_tool_base,
    berater_tool_description,
    termine_tool_base,
    termine_tool_description,
    website_tool_description,
    website_tool_multi,
)
from agenturdaten import make_buchungen_agentur_tool
import kundendaten
import passolution
import unterlagen
from kundendaten import make_buchungen_tool
import tool_history

# Kein gRPC: gRPC gab unter gunicorn -k gevent die Kontrolle nicht ab, jeder
# Gemini-Aufruf fror den einzigen Worker samt Website ein (gemessen 2026-10-26).
# Seit langchain-google-genai 4 läuft alles über das google-genai-SDK (HTTP via
# httpx), ein transport-Parameter existiert nicht mehr. Gilt für jeden
# Gemini-Client im Prozess.
#
# Die 4er-Version reicht die Thought Signatures der Tool-Aufrufe zurück an
# Gemini; ohne sie lehnt die API seit 2026-12-02 jeden Schritt nach einem
# Tool-Aufruf mit 400 ab (36 % der Nachrichten blieben ohne Antwort).
model = ChatGoogleGenerativeAI(
    model="gemini-2.5-flash",
    google_api_key=GEMINI_API_KEY,
    temperature=0.1,
)

# Nur für das Nachfassen nach einer leeren Antwort (siehe _NACHFASS): ohne
# Thinking kann ein Zug nicht nur aus Gedanken bestehen.
model_ohne_denken = ChatGoogleGenerativeAI(
    model="gemini-2.5-flash",
    google_api_key=GEMINI_API_KEY,
    temperature=0.1,
    thinking_budget=0,
)


@tool(description=website_tool_description)
def chamaeleon_website_tool(
    url_paths: list[str], abschnitt: str = "", orte: list[str] | None = None
) -> str:
    """LangChain tool wrapper for the base website tool."""
    return website_tool_multi(url_paths, abschnitt, orte)


@tool(description=country_faq_tool_description)
def country_faq_tool(country: str) -> str:
    """LangChain tool wrapper for the country FAQ tool."""
    return country_faq_tool_base(country)


@tool(description=berater_tool_description)
def erlebnisberater_tool(url_path: str) -> str:
    """LangChain tool wrapper for the berater tool."""
    return berater_tool_base(url_path)


@tool(description=termine_tool_description)
def termine_tool(
    url_path: str,
    jahr: int | None = None,
    monat: int | None = None,
    nur_freie: bool = False,
) -> str:
    """LangChain tool wrapper for the termine tool."""
    return termine_tool_base(url_path, jahr, monat, nur_freie)


def make_reiseinfo_tool(
    seiten_vorgang: str = "", kunden_id: str = "", agentur_id: str = ""
):
    """Build the per-request Reiseinfo tool, bound to this requester by closure.

    Which booking is meant comes from the request, not from the model: the open
    trip page (VRRVORGANG) or, failing that, the requester's next trip. The model
    may still name another booking, but only one that belongs to this customer
    or agency — the number is checked against their own bookings, never trusted.

    It never has to look a number up either: that second call is exactly where it
    used to narrate „ich schaue gleich nach“ and end the turn instead of
    answering.
    """

    # Bewusst lose getypt: ein Wert, den die Validierung ablehnt (gemessen
    # 2026-09-27: quelle="dokumente", abschnitt=None), kommt beim Modell als
    # Tool-Fehler an, und es sagt dem Gast „da ist ein Fehler aufgetreten“.
    # Normalisiert wird in reiseinfo_tool_base.
    @tool(description=reise_info_tools_description)
    def reiseinfo_tool(
        vorgangsnummer: str | None = "",
        quelle: str | None = "auto",
        abschnitt: str | None = "",
        tag: int | None = 0,
    ) -> str:
        """LangChain tool wrapper for the Reiseinfo tool."""
        return reiseinfo_tool_base(
            vorgangsnummer or "", seiten_vorgang, kunden_id, agentur_id,
            quelle=quelle or "auto", abschnitt=abschnitt or "", tag=tag or 0,
        )

    return reiseinfo_tool


# Das Widget schickt seine Begrüßung als erste Assistenten-Nachricht mit (es
# liest jede Blase im Chatfenster als Verlauf). Gemini 2.5 Flash antwortete auf
# [System, Assistent, Nutzer] bei langem Prompt und Tool-Frage mit einer leeren
# Antwort (finish_reason STOP, 0 Tokens) — dreimal identisch, dann der
# Fallback. Gemessen 2026-09-30: mit Begrüßung 3/3 leer, ohne 0/13. Die
# Begrüßung fällt deshalb weg; nur der Vorname daraus geht in den System-Prompt.
_GRUSS_NAME = re.compile(r"^\s*(?:<p>)?\s*Hallo ([^!<>\n]{1,40})!")
# Der Name kommt vom Client und landet im System-Prompt — nur was nach einem
# Vornamen aussieht (höchstens drei Wörter, 30 Zeichen), nie beliebiger Text.
_NAME_WORT = r"[^\W\d_](?:[^\W\d_]|[.'-])*"
_NAME_ERLAUBT = re.compile(rf"^(?=.{{1,30}}$){_NAME_WORT}(?: {_NAME_WORT}){{0,2}}$")


def begruessung_abtrennen(messages: list) -> tuple[list, str, bool]:
    """Assistenten-Nachrichten vor der ersten Nutzerfrage abtrennen.

    Gibt ``(rest, vorname, begruesst)`` zurück: den Verlauf ab der ersten
    Nutzernachricht, den Vornamen aus „Hallo <Name>!" ("" wenn keiner) und ob
    überhaupt eine Begrüßung davor stand.
    """
    i = 0
    vorname = ""
    while i < len(messages) and messages[i].get("role") == "assistant":
        treffer = _GRUSS_NAME.match(str(messages[i].get("content") or ""))
        if treffer and not vorname and _NAME_ERLAUBT.match(treffer.group(1).strip()):
            vorname = treffer.group(1).strip()
        i += 1
    return messages[i:], vorname, i > 0


def begruessung_block(vorname: str, begruesst: bool) -> str:
    """Was das Modell aus der weggefallenen Begrüßung noch wissen muss."""
    if not begruesst:
        return ""
    block = (
        "\n\nBegrüßung: Das Chatfenster hat den Nutzer bereits begrüßt und dich "
        "als Leon vorgestellt. Beginne deine Antworten deshalb nie mit einer "
        "Begrüßung oder Anrede (kein „Hallo …“), sondern direkt mit der Sache."
    )
    if vorname:
        block += (
            f" Zur Information: Der Vorname des Nutzers ist {vorname}. Nenne ihn "
            "nur, wenn er danach fragt oder es inhaltlich nötig ist."
        )
    return block


def convert_messages_to_langchain(
    messages: list, gespeicherte_turns: dict[int, list] | None = None
) -> list:
    """Convert generic message format to LangChain message objects.

    ``gespeicherte_turns`` (aus tool_history) kommen vor die erste Antwort
    ihres Turns, in der Form, die der Graph selbst erzeugt hätte:
    Human → AI(tool_calls) → Tool … → AI(Text). Ein Turn ohne Antwort im
    Verlauf wird übersprungen.
    """
    gespeicherte_turns = gespeicherte_turns or {}
    chat_history = []
    turn = 0
    eingefuegt = set()
    for msg in messages:
        if msg["role"] == "user":
            turn += 1
            chat_history.append(HumanMessage(content=msg["content"]))
        elif msg["role"] == "assistant":
            if turn in gespeicherte_turns and turn not in eingefuegt:
                eingefuegt.add(turn)
                chat_history.extend(_replay_nachrichten(gespeicherte_turns[turn]))
            chat_history.append(AIMessage(content=msg["content"]))
    return chat_history


def _replay_nachrichten(verlauf: list) -> list:
    nachrichten = []
    for eintrag in verlauf:
        if eintrag["typ"] == "ai_tool_calls":
            signaturen = {tc["id"]: tc["sig"] for tc in eintrag["tool_calls"] if tc.get("sig")}
            nachrichten.append(
                AIMessage(
                    content="",
                    additional_kwargs={_SIGNATUREN: signaturen} if signaturen else {},
                    tool_calls=[
                        {
                            "name": tc["name"],
                            "args": tc["args"],
                            "id": tc["id"],
                            "type": "tool_call",
                        }
                        for tc in eintrag["tool_calls"]
                    ],
                )
            )
        elif eintrag["typ"] == "tool":
            nachrichten.append(
                ToolMessage(
                    content=eintrag["content"],
                    tool_call_id=eintrag["tool_call_id"],
                    name=eintrag.get("name") or None,
                )
            )
    return nachrichten


# Abschaltbar per env auf Railway, ohne Code-Deploy: aus = kein Speichern, kein
# Einfügen, Verhalten wie vor der Tool-Historie.
TOOL_HISTORY_ENABLED = os.getenv("TOOL_HISTORY_ENABLED", "true").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

# Verfügbarkeiten kippen innerhalb der TTL. Ein zwei Stunden altes „3 Plätze
# frei“ als Tool-Ergebnis im Verlauf behauptet das Modell selbstbewusst weiter;
# der Termine-Index ist lokal, ihn erneut zu fragen kostet nichts.
_NICHT_SPEICHERN = {"termine_tool"}


def _identitaet(kunden_id: str, agentur_id: str) -> str:
    if kunden_id:
        return f"kunde:{kunden_id}"
    if agentur_id:
        return f"agentur:{agentur_id}"
    return ""


# Hier legt langchain-google-genai die Thought Signature jedes Tool-Aufrufs ab
# ({tool_call_id: base64}). Gemini verlangt sie zurück, wenn der Aufruf erneut
# im Verlauf steht; fehlt sie im Replay, kommt 400 und der Turn läuft ein
# zweites Mal ohne Tool-Historie.
_SIGNATUREN = "__gemini_function_call_thought_signatures__"


def _tool_verlauf(nachrichten: list, tool_names: list[str]) -> list:
    """Die Tool-Schritte eines Laufs im Speicherformat von tool_history.

    Ausgeschlossen wird paarweise: fällt ein Aufruf weg (termine_tool, oder ein
    Name, den der Server nie gebunden hat), fällt sein Ergebnis mit, und ein
    AI-Schritt ohne verbleibende Aufrufe entfällt ganz. Jedes Ergebnis bekommt
    die Uhrzeit, zu der es geholt wurde — dieselbe Berliner Zeit wie im
    System-Prompt.
    """
    erlaubt = set(tool_names) - _NICHT_SPEICHERN
    stand = datetime.datetime.now(pytz.timezone("Europe/Berlin")).strftime("%H:%M")
    behalten: set = set()
    verlauf = []
    for message in nachrichten:
        if isinstance(message, ToolMessage):
            if message.tool_call_id in behalten:
                verlauf.append(
                    {
                        "typ": "tool",
                        "tool_call_id": message.tool_call_id,
                        "name": message.name or "",
                        "content": f"[Stand {stand}] "
                        + (
                            message.content
                            if isinstance(message.content, str)
                            else text_aus_content(message.content)
                        ),
                    }
                )
        elif getattr(message, "tool_calls", None):
            signaturen = (getattr(message, "additional_kwargs", None) or {}).get(
                _SIGNATUREN
            ) or {}
            calls = [
                {"name": tc["name"], "args": tc.get("args") or {}, "id": tc.get("id") or ""}
                | ({"sig": signaturen[tc["id"]]} if tc.get("id") in signaturen else {})
                for tc in message.tool_calls
                if tc.get("name") in erlaubt and tc.get("id")
            ]
            if calls:
                behalten.update(tc["id"] for tc in calls)
                verlauf.append({"typ": "ai_tool_calls", "tool_calls": calls})
    return verlauf


def _tool_schluessel(tc: dict) -> tuple[str, str]:
    return tc.get("name", ""), json.dumps(tc.get("args") or {}, sort_keys=True, default=str)


def _session_kurz(session_id: str) -> str:
    # Die session_id ist der Bearer der Kunden-Bindung und gehört nicht ins Log.
    return hashlib.sha256(session_id.encode()).hexdigest()[:12]


# Lehnt Gemini die eingefügte Form ab, kommt das als 400 / INVALID_ARGUMENT.
# Nur dann lohnt ein Lauf ohne Replay; 429, 5xx und Timeouts würden dabei nur
# jeden Tool-Aufruf ein zweites Mal ausführen.
_FORMFEHLER = re.compile(r"\b400\b|INVALID_ARGUMENT")


# Single '*' between two word characters is the German Genderstern (e.g.
# "Berater*innen"), not Markdown emphasis. Escape it so mistune doesn't render
# the text between two such stars as italics, but only outside HTML tags so
# that '*' inside e.g. an href stays untouched.
#
# Als HTML-Entity, nicht als "\*" (2026-09-25): schreibt Gemini selbst HTML
# ("<p>…</p>"), reicht mistune den Block unveraendert durch, und der Backslash
# stand sichtbar im Chat ("Mitarbeiter\*innen"). &#42; zeigt der Browser in
# beiden Faellen als Stern. Ein Backslash, den das Modell schon selbst
# davorgesetzt hat, faellt dabei mit weg.
_genderstern_pattern = re.compile(r"(?<=\w)\\?\*(?=\w)")
_html_tag_pattern = re.compile(r"(<[^>]*>)")


def escape_genderstern(text: str) -> str:
    """Escape Genderstern asterisks outside HTML tags before Markdown rendering."""
    parts = _html_tag_pattern.split(text)
    for i in range(0, len(parts), 2):  # even indices are text outside tags
        parts[i] = _genderstern_pattern.sub("&#42;", parts[i])
    return "".join(parts)


# Gemini schreibt Attribute gelegentlich JSON-escaped: <a href=\"…\">
# (gemessen 2026-09-25, 1 von 5 Laeufen im Koffer-Fall). Das ist kein gueltiges
# HTML, mistune maskiert den Tag, und der Kunde sieht "<a href=…>" als Text statt
# des Links. Repariert wird nur innerhalb von Tags.
def entferne_escapte_anfuehrungszeichen(text: str) -> str:
    """``\\"`` und ``\\'`` in HTML-Tags zu schlichten Anführungszeichen."""
    teile = _html_tag_pattern.split(text)
    for i in range(1, len(teile), 2):  # ungerade Indizes sind Tags
        teile[i] = teile[i].replace('\\"', '"').replace("\\'", "'")
    return "".join(teile)


# Der Prompt sagt "Verwende einfach die relativen URLs, z.B. "/Impressum"" — mal
# setzt Gemini daraus einen Link, mal steht der Pfad nackt im Satz
# ("… findest du unter /Afrika/Uganda/Gorilla."), und dann war er nicht
# anklickbar (Owner, 2026-09-25). Verlinkt wird nur ein Pfad, den es auf der
# Website gibt (all_sites), nur ausserhalb von Tags und von bestehenden <a>,
# und ohne das Satzzeichen dahinter: der Pfad-Zeichensatz kennt keinen Punkt.
# Geprueft wird gegen all_sites selbst, nicht gegen eine Kopie: der naechtliche
# Sitemap-Sync tauscht die Liste in place aus.
_nackter_pfad = re.compile(
    r"(?<![\w/\\.:=\"'#-])(/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*)(#[A-Za-z0-9_-]+)?(?![\w/])"
)


def verlinke_nackte_pfade(html: str) -> str:
    """Bekannte Website-Pfade im Fliesstext als Link setzen; alles andere bleibt."""
    teile = _html_tag_pattern.split(html)
    in_link = 0
    for i, teil in enumerate(teile):
        if i % 2:  # Tag
            if re.match(r"<a[\s>]", teil, re.I):
                in_link += 1
            elif re.match(r"</a\s*>", teil, re.I):
                in_link = max(0, in_link - 1)
            continue
        if in_link:
            continue

        def _link(m: re.Match) -> str:
            pfad, anker = m.group(1), m.group(2) or ""
            if pfad == "/" or pfad not in all_sites:
                return m.group(0)
            return f'<a href="{pfad}{anker}" target="_blank">{pfad}{anker}</a>'

        teile[i] = _nackter_pfad.sub(_link, teil)
    return "".join(teile)


def _html(reply: str) -> str:
    return verlinke_nackte_pfade(mistune.markdown(escape_genderstern(reply), escape=False))


# ponytail: schneidet auch ein echtes "<" oder "[" im Fließtext bis zum nächsten Stand ab; nur Vorschau.
_OFFENES_ENDE = re.compile(r"(<[^>]*|\[[^\]]*(\]\([^)]*)?)$")


def _ohne_offenes_ende(text: str) -> str:
    return _OFFENES_ENDE.sub("", entferne_escapte_anfuehrungszeichen(text))


# Gemini verschreibt sich beim Abschreiben langer Ziffernfolgen: Tool lieferte
# "Tel. +96897081877", die Antwort hatte "+968970818877" (eine 8 zu viel;
# live 2026-10-02, Buchung 199095, 2 von 6 Laeufen, danach 0 von 32). Der
# Code dazwischen aendert keine Ziffer. Eine Nummer, die in keiner Quelle steht
# (Prompt, Kundennachricht, Tool-Ergebnis), aber genau eine Ziffer von genau
# einer Quellnummer entfernt ist, wird auf die Quelle zurueckgesetzt. Alles
# andere bleibt, wie es ist: es wird nichts geraten.
_TELEFON = re.compile(r"\+?\d[\d \-]{5,}\d")


def _ziffern(text: str) -> str:
    return re.sub(r"\D", "", text)


def _eine_ziffer_daneben(a: str, b: str) -> bool:
    """Levenshtein-Abstand genau 1 (eine Ziffer zu viel, zu wenig oder falsch)."""
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if abs(len(a) - len(b)) != 1:
        return False
    kurz, lang = sorted((a, b), key=len)
    return any(lang[:i] + lang[i + 1 :] == kurz for i in range(len(lang)))


def telefonnummern_angleichen(reply: str, quellen: str) -> str:
    """Um eine Ziffer verschriebene Telefonnummern auf die Quellnummer setzen."""
    bekannt: dict[str, str] = {}
    for nummer in _TELEFON.findall(quellen):
        if len(_ziffern(nummer)) >= 8:
            bekannt.setdefault(_ziffern(nummer), nummer.strip(" -"))

    def _angleichen(m: re.Match) -> str:
        ziffern = _ziffern(m.group(0))
        if len(ziffern) < 8 or ziffern in bekannt:
            return m.group(0)
        nah = [z for z in bekannt if _eine_ziffer_daneben(ziffern, z)]
        return bekannt[nah[0]] if len(nah) == 1 else m.group(0)

    return _TELEFON.sub(_angleichen, reply)


_NORMALE_FINISH_REASONS = {"STOP", "stop", "end_turn"}

# Gemini kuendigt gelegentlich an, nachzusehen, und beendet dann den Zug ohne
# Tool-Aufruf: "Super, Namibia ist eine fantastische Wahl! Ich schaue mal,
# welche Reisen für euch passen." (gemessen 2026-09-25, trotz Prompt-Regel 1
# von 5 Laeufen; schon 2026-08-10 beim Reiseinfo-Tool). Der Kunde wartet dann
# auf etwas, das nie kommt. Erkannt wird nur die Ankuendigung OHNE Tool-Aufruf
# im selben Zug; dann gibt es genau einen Anstoss.
_ANKUENDIGUNG = re.compile(
    r"\b(?:ich schaue|schaue ich|ich sehe (?:mal |kurz |gleich )?nach"
    r"|sehe ich (?:mal |kurz |gleich )?nach|ich prüfe|prüfe ich|ich suche"
    r"|suche ich|einen (?:kleinen |kurzen )?moment)\b",
    re.IGNORECASE,
)

_ANSTOSS = (
    "(Hinweis an dich: Du hast angekündigt nachzusehen, aber kein Tool aufgerufen. "
    "Ruf jetzt das passende Tool auf und antworte direkt mit dem Ergebnis, ohne Ankündigung.)"
)


# Nur der letzte Satz zaehlt, und nur ohne Frage und ohne Bedingung: "Nenn mir
# deine Buchungsnummer, dann prüfe ich das" und "Hast du einen Moment Zeit?"
# sind gute Rueckfragen, "Ich suche dir gern etwas raus: Da passen …" hat schon
# das Ergebnis (Review 2026-09-26). Die ersetzte ein Anstoss sonst.
_BEDINGUNG = re.compile(r"\b(?:dann|sobald|wenn|falls)\b", re.IGNORECASE)


def kuendigt_nur_an(reply: str) -> bool:
    """Endet die Antwort mit der Ankündigung, nachzusehen? Nur sinnvoll, wenn kein Tool lief."""
    text = re.sub(r"<[^>]+>", " ", reply).strip()
    if "?" in text:
        return False
    saetze = [s for s in re.split(r"(?<=[.!…:])\s+", text) if s.strip()]
    letzter = saetze[-1] if saetze else ""
    return bool(_ANKUENDIGUNG.search(letzter)) and not _BEDINGUNG.search(letzter)

_MAX_VERSUCHE = 3

_MAX_VORFALL_ZEILEN = 5

_RETRY_ZEITBUDGET_S = 6.0

# Leere Antworten sind Züge, die nur aus Thinking bestehen: finish_reason STOP,
# output_tokens == reasoning-Tokens (nachgestellt 2026-10-22 mit Prod-Verläufen,
# 91 Fallbacks seit 08-05). Ein identischer Neustart kommt bei temperature=0.1
# oft identisch leer zurück, und nach langen Tool-Läufen (9-14 s) gab es wegen
# des 6-s-Budgets gar keinen. Deshalb wird nachgefasst statt neu gestartet: der
# Stand samt Tool-Ergebnissen bleibt, nur die leere Nachricht fällt weg.
_NACHFASS = (
    "(Hinweis an dich: Deine letzte Antwort war leer. Antworte jetzt direkt auf "
    "die letzte Nachricht des Gastes, mit dem, was du schon weißt oder nachgeschlagen hast.)"
)

# Nachfassen kostet ohne Thinking rund 1 s; das Widget bricht nach 30 s ab.
_NACHFASS_ZEITBUDGET_S = 25.0

# Auch ein kaputter Tool-Aufruf ohne Text ist kein Endzustand: mit dem Hinweis
# ist die Eingabe eine andere. SAFETY & Co. bleiben endgültig.
_NACHFASSBARE_FINISH_REASONS = {"", "MALFORMED_FUNCTION_CALL"}

EMPTY_ANSWER_FALLBACK = (
    "Entschuldige, da ist mir gerade keine Antwort gelungen. "
    "Stell mir die Frage gerne noch einmal."
)


def auffaelliger_finish_reason(message) -> str:
    """Return ``message``'s finish_reason if it is anything but a normal stop.

    Empty string when the message carries no finish_reason at all (System-,
    Human- und Tool-Nachrichten) or when the step ended normally.
    """
    metadata = getattr(message, "response_metadata", None) or {}
    grund = metadata.get("finish_reason") or ""
    if not isinstance(grund, str):
        grund = str(grund)
    return "" if grund in _NORMALE_FINISH_REASONS else grund


def text_aus_content(content) -> str:
    """Den Text aus ``content`` ziehen, egal ob String oder Blockliste.

    LangChain typisiert ``AIMessage.content`` als ``str | list[str | dict]``;
    Gemini liefert die Liste, sobald Thinking- oder Multimodal-Blöcke im Spiel
    sind. Ohne diese Normalisierung gilt eine vollständig richtige Antwort als
    leer, wird dreimal wiederholt und am Ende durch den Entschuldigungssatz
    ersetzt — der Kunde bekäme ein Scheitern gemeldet, während die Antwort
    danebenliegt.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        teile = []
        for block in content:
            if isinstance(block, str):
                teile.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                teile.append(block["text"])
        return "".join(teile)
    return ""


# Gesamtwartezeit für den Buchungsabruf beim Prompt-Bau. Der requests-timeout
# aus kundendaten.TIMEOUT (8 s) gilt je Socket-Schritt, nicht für die
# Gesamtdauer — genau deshalb steht hier eine zweite, harte Schranke.
# 5 s statt 1 s (Owner, 2026-09-30): kalt gemessen 0,4 s Hop 1 plus 3,8 s für
# die parallelen Statusabrufe (der langsamste /get/buchung bestimmt die Dauer).
# Mit 1 s bekam der Prompt bei kaltem Cache gar keine Reise. Warm kostet es nichts.
REISE_TIMEOUT_S = 5.0


def reise_fuer_links(endpoint: str, kunden_id: str) -> tuple[str, str]:
    """Welche Reise die MeinChamäleon-Links meinen: ``(vorgang, label)``.

    Rangfolge:
      1. formal gültiges VRRVORGANG in der URL → diese Nummer, OHNE API-Abruf.
         Das ist der Stand von heute und funktioniert auch bei TourOne-Ausfall;
         wer auf seiner Reiseseite steht, meint diese Reise.
      2. sonst die nächste offene Reise aus den (gecachten) Buchungen.
      3. sonst leer → im Prompt bleiben nur die Übersichts-Links.

    Der Abruf darf den Chat nie aufhalten: höchstens ``REISE_TIMEOUT_S``, dann
    geht es ohne Reise-Links weiter. Beim Login hat /kunde/auth den Cache in der
    Regel längst gefüllt (siehe app.py), der Normalfall kostet also nichts.
    """
    if not kunden_id:
        return "", ""
    seiten_vorgang = _vrrvorgang_from_url(endpoint)
    if seiten_vorgang:
        # Das Label kommt aus der (gecachten) groben Liste. Ohne es überlas
        # Leon die Dokumentliste: „Wo finde ich meine Reiseanmeldung?“ ging auf
        # der Reiseseite 0 von 4 Mal richtig aus, mit Label 5 von 5 (05.10.2026).
        # Ausfall oder fremde Nummer → "" wie bisher.
        suche = gevent.spawn(_label_zur_reise, kunden_id, seiten_vorgang)
        try:
            return seiten_vorgang, suche.get(timeout=REISE_TIMEOUT_S)
        except gevent.Timeout:
            return seiten_vorgang, ""

    # Eigener Greenlet statt Timeout um den Aufruf (Review 2026-09-24): der
    # Chat wartet hoechstens REISE_TIMEOUT_S, der Abruf laeuft aber zu Ende und
    # fuellt die Caches. Mit einem Timeout um den Aufruf wuerde er abgebrochen,
    # nichts landete im Cache, und bei einem TourOne ueber 1 s zahlte JEDE
    # Nachricht die volle Sekunde aufs Neue.
    auflosung = gevent.spawn(_naechste_reise, kunden_id)
    try:
        return auflosung.get(timeout=REISE_TIMEOUT_S)
    except gevent.Timeout:
        return "", ""


def _label_zur_reise(kunden_id: str, vorgang: str) -> str:
    try:
        for b in kundendaten._buchungen_roh(kunden_id) or []:
            if str(b.get("vorgang") or "") == vorgang:
                return kundendaten.reise_label(b)
    except Exception as e:
        print(f"[agent] Label der Reise nicht abrufbar: {type(e).__name__}")
    return ""


def _naechste_reise(kunden_id: str) -> tuple[str, str]:
    """Hop 1 (gecacht), dann die erste offene, nicht stornierte Reise.

    Scheitert ein Abruf — auch die Statuspruefung —, bleiben nur die
    Uebersichts-Links, nie ein Link auf eine womoeglich tote Buchung. Gefangen
    wird HIER und nicht beim Warten: die Exception eines Greenlets schreibt
    gevent sonst samt Traceback ins Log, und die requests-Exception traegt die
    volle Request-URL und damit die Kundennummer.
    """
    try:
        buchungen = kundendaten._buchungen_roh(kunden_id)
        if not buchungen:
            return "", ""
        heute = kundendaten.heute_berlin()
        # Die Statusprüfung unten fragt der Reihe nach. Bei neun stornierten vor
        # der ersten lebenden waren das kalt 5 s — sequenziell zu lang, der
        # Prompt bekam gar keine Reise. Also alle kommenden vorher nebenläufig in
        # den Hop-2-Cache holen; die Prüfung liest dann nur noch aus dem Cache.
        kundendaten._hop2_alle(kundendaten.select(buchungen, "kommende", 0, heute))
        return kundendaten.naechste_offene_reise(
            buchungen,
            heute,
            storniert=lambda v: kundendaten.ist_storniert(kundendaten.buchungsstatus(v)),
        )
    except Exception as e:
        print(
            f"[agent] buchungen für die Reise-Links nicht abrufbar: "
            f"{type(e).__name__}"
        )
        return "", ""


def _dokumente_der_reise(kunden_id: str, vorgang: str) -> str:
    """Die Dokumentnamen der gemeinten Buchung als ein String; "" ohne Treffer.

    Der Prompt soll wissen, was es gibt UND was fehlt (keine Reiseanmeldung),
    sonst antwortet Leon aus der FAQ und gibt die Reisebestätigung dafür aus.
    Die Nummer kann aus der URL stammen, deshalb nur, wenn sie zu den eigenen
    Buchungen des Kunden gehört. Ausfall → "" (der Chat läuft ohne Liste weiter).
    """
    try:
        if vorgang not in (kundendaten.vorgangsnummern(kunden_id) or []):
            return ""
        buchung = kundendaten._buchung_roh(vorgang)
        if not isinstance(buchung, dict) or kundendaten.ist_storniert(buchung.get("status")):
            return ""
        namen = []
        for e in unterlagen._eintraege(buchung.get("unterlagen")):
            name = unterlagen._anzeigename(e.get("name"))
            if name and unterlagen.dokument_art(name) != "teilnehmerdaten" and name not in namen:
                namen.append(name)
        return ", ".join(namen)[:800]
    except Exception as e:
        print(f"[agent] Dokumente der Reise nicht abrufbar: {type(e).__name__}")
        return ""


def reise_dokumente(kunden_id: str, vorgang: str) -> str:
    """``_dokumente_der_reise`` mit derselben Wartegrenze wie ``reise_fuer_links``."""
    if not kunden_id or not vorgang:
        return ""
    abruf = gevent.spawn(_dokumente_der_reise, kunden_id, vorgang)
    try:
        return abruf.get(timeout=REISE_TIMEOUT_S)
    except gevent.Timeout:
        return ""


def call_stream(
    messages: list,
    endpoint: str,
    kundenberater_name: str = "",
    kundenberater_telefon: str = "",
    is_agentur: bool = False,
    page_content: str = "",
    kunden_id: str = "",
    agentur_id: str = "",
    session_id: str = "",
    client_ip: str = "",
):
    """
    Streaming version of the call function that yields events during processing.

    Args:
        messages: List of message dictionaries with 'role' and 'content' keys
        endpoint: Current website endpoint the user is on
        kundenberater_name: Name of the customer advisor for this trip/page
        kundenberater_telefon: Phone number of the customer advisor for this trip/page
        is_agentur: Whether the request comes from the Reisebüro/agency area
        page_content: Widget-scraped content of the current (agentur) page,
            already markdownified and capped by markdownify_page_html
        kunden_id: Validated ID of the logged-in MeinChamäleon customer
            (already through parse_kunden_id); "" outside Kunden-Modus
        agentur_id: Agenturnummer from the server-side verified binding;
            "" unless the agency is authenticated. is_agentur alone is only a
            header mirror and never unlocks booking data.
        session_id: Chat session of the widget; keys the tool history
            (tool_history.py). "" switches it off: nothing saved, nothing replayed.
        client_ip: Real client IP, read by app.py inside the request context.
            Only keys the Passolution quota; "" (local, eval) is exempt.

    Yields:
        dict: Events with 'type' and 'data' keys
    """
    messages, gruss_vorname, begruesst = begruessung_abtrennen(messages)

    # Detect countries: im Chat oder im Laender-Teil der Seite
    # (/Asien/Singapur-Malaysia/Borneo -> Malaysia). Ohne die Seite fehlte auf
    # den Singapore-Airlines-Reisen die Sitzplatz-FAQ, Leon sagte "ab 20 €".
    teile = endpoint.split("/")
    seiten_land = agent_base.umlaute(teile[2]).replace("-", " ") if len(teile) > 2 else ""
    detected_countries: list[str] = []
    for country in agent_base.laender_faqs:  # zur Laufzeit: faq_sync.load() bindet neu
        if country in seiten_land or any(country in msg["content"] for msg in messages):
            detected_countries.append(country)

    # Welche Reise die MeinChamäleon-Links meinen, wird HIER entschieden, nicht
    # im Prompt-Bau und nicht vom Modell: format_system_prompt bekommt zwei
    # fertige Strings und bleibt damit eine reine Textfunktion ohne Netz.
    reise_vorgang, reise_label = reise_fuer_links(endpoint, kunden_id)
    reise_dokumente_liste = reise_dokumente(kunden_id, reise_vorgang)

    # Format system prompt with current time and endpoint
    system_prompt = format_system_prompt(
        endpoint,
        detected_countries,
        kundenberater_name,
        kundenberater_telefon,
        is_agentur,
        page_content,
        is_kunde=bool(kunden_id),
        has_agentur_daten=bool(agentur_id),
        reise_vorgang=reise_vorgang,
        reise_label=reise_label,
        reise_dokumente=reise_dokumente_liste,
    ) + begruessung_block(gruss_vorname, begruesst)

    # Was das Modell in früheren Turns nachgeschlagen hat (tool_history.py).
    # Turn i = die i-te Nutzernachricht des Verlaufs, ohne die Begrüßung davor.
    if not TOOL_HISTORY_ENABLED:
        session_id = ""
    identitaet = _identitaet(kunden_id, agentur_id)
    fragen = [str(m.get("content") or "") for m in messages if m["role"] == "user"]
    gespeicherte_turns = tool_history.load(
        tool_history._store,
        session_id,
        identitaet,
        fingerprints=dict(enumerate(fragen, start=1)),
    )

    # Convert messages to LangChain format
    chat_history = [
        SystemMessage(content=system_prompt)
    ] + convert_messages_to_langchain(messages, gespeicherte_turns)

    # Initialize recommendation containers
    recommendations = set[str]()

    # Einreise und Visum: Passolution statt visum.de (Design
    # passolution-einreise). Ersetzt das frühere visa_tool; zwei Tools für
    # dieselbe Frage änderten die Toolwahl von Gemini.
    tools = [
        passolution.make_einreise_tool(
            endpoint, kunden_id, agentur_id, client_ip, reise_vorgang, reise_label
        ),
        chamaeleon_website_tool,
        country_faq_tool,
        termine_tool,
        erlebnisberater_tool,
    ]
    if kunden_id:
        tools.append(make_buchungen_tool(kunden_id))
    if agentur_id:
        tools.append(make_buchungen_agentur_tool(agentur_id))
    # Die Reiseinfos hängen an einer Buchung. Ohne Kunden- oder Agenturbindung
    # gibt es keine — und ein anonymer Besucher könnte damit nur raten, zu
    # welchem Land eine fremde Buchungsnummer gehört.
    if kunden_id or agentur_id:
        tools.append(
            make_reiseinfo_tool(
                seiten_vorgang=_vrrvorgang_from_url(endpoint) if kunden_id else "",
                kunden_id=kunden_id,
                agentur_id=agentur_id,
            )
        )
    agent_executor = create_react_agent(model, tools=tools)
    
    tool_names = [getattr(t, "name", str(t)) for t in tools]

    try:
        start = time.monotonic()
        angestossen = False
        nachgefasst = False
        # Was dieser Turn erzeugt, über alle Versuche: Nachfassen setzt auf dem
        # Stand des vorigen Laufs auf, dessen Tool-Aufrufe sollen mitgespeichert werden.
        turn_basis = len(chat_history)
        teil_id, teil, gesendet = None, "", 0
        for versuch in range(1, _MAX_VERSUCHE + 1):
            tool_aufgerufen = False
            # Ab hier beginnt, was DIESER Lauf erzeugt. Davor liegen Verlauf und
            # eingefügte Tool-Historie; die würden sonst bei jedem Folgeturn als
            # frische Tool-Aufrufe gemeldet und erneut gespeichert.
            basis = len(chat_history)
            # Nur das LETZTE Event wird gebraucht (die Endantwort). Eine Liste
            # aller Events hielte bei stream_mode="values" jeden Zwischenstand
            # inklusive der vollen Tool-Ergebnisse bis zum Turn-Ende am Leben.
            letztes_event = None
            # Ein kaputter Tool-Aufruf ist auch dann das Signal, das wir suchen,
            # wenn der Graph sich danach fängt: das Modell korrigiert sich im
            # nächsten Schritt, der Kunde bekommt eine gute Antwort — und im
            # Leer-Pfad unten sähen wir davon nie etwas. Deshalb wird JEDE
            # Nachricht geprüft, nicht nur die letzte. stream_mode="values"
            # liefert bei jedem Event die GESAMTE Historie erneut (siehe
            # kundendaten.filter_new_tool_calls), deshalb der Set: sonst stünde
            # ein Vorfall einmal pro Folge-Event im Log. Der Set lebt pro
            # Versuch, damit ein zweiter Lauf seine eigenen Vorfälle meldet.
            gemeldete_vorfaelle: set = set()
            try:
                for item in agent_executor.stream(
                    {"messages": chat_history}, stream_mode=["values", "messages"]
                ):
                    # Mehrere Modi liefern (modus, daten); die Test-Stubs liefern nur das values-Dict.
                    modus, event = item if isinstance(item, tuple) else ("values", item)
                    if modus == "messages":
                        chunk = event[0]
                        if isinstance(chunk, AIMessageChunk):
                            if chunk.id != teil_id:
                                teil_id, teil, gesendet = chunk.id, "", 0
                            teil += text_aus_content(chunk.content)
                            if len(teil) - gesendet >= 20:
                                gesendet = len(teil)
                                yield {"type": "partial", "data": {"reply": _html(_ohne_offenes_ende(teil))}}
                        continue
                    letztes_event = event

                    # Check if there are new messages with tool calls
                    if "messages" in event:
                        for message in event["messages"][basis:]:
                            # Auffälliger finish_reason — nur Metadaten ins Log:
                            # Toolnamen, Zähler, Token-Verbrauch. Nie Nachrichten-
                            # text, nie Tool-Argumente, nie eine Kundennummer.
                            grund = auffaelliger_finish_reason(message)
                            if grund and len(gemeldete_vorfaelle) < _MAX_VORFALL_ZEILEN:
                                schluessel = getattr(message, "id", None) or id(message)
                                if schluessel not in gemeldete_vorfaelle:
                                    gemeldete_vorfaelle.add(schluessel)
                                    # Der Toolname kommt roh aus der Modellantwort und
                                    # ist NICHT gegen die deklarierten Tools geprüft
                                    # (langchain_google_genai übernimmt ihn ungefiltert).
                                    # Also nur durchlassen, was der Server selbst
                                    # gebunden hat — sonst schreibt das Modell in
                                    # unser Log.
                                    namen = [
                                        tc.get("name", "")
                                        if tc.get("name", "") in tool_names
                                        else "<unbekannt>"
                                        for tc in (
                                            getattr(message, "tool_calls", None) or []
                                        )
                                    ]
                                    print(
                                        f"[agent] auffälliger finish_reason={grund!r} "
                                        f"versuch={versuch}/{_MAX_VERSUCHE} "
                                        f"tool_calls={namen} "
                                        f"tools_gebunden={tool_names} "
                                        f"nachrichten={len(event['messages'])} "
                                        f"usage={getattr(message, 'usage_metadata', None)}"
                                    )

                            # Check for tool calls in AI messages
                            if hasattr(message, "tool_calls") and message.tool_calls:
                                tool_aufgerufen = True
                                for tool_call in message.tool_calls:
                                    yield {
                                        "type": "tool_call",
                                        "data": {
                                            "name": tool_call["name"],
                                            "args": tool_call["args"],
                                            "id": tool_call.get("id", ""),
                                        },
                                    }

                            # Check for tool responses
                            if hasattr(message, "content") and isinstance(
                                message.content, list
                            ):
                                for content_item in message.content:
                                    if (
                                        isinstance(content_item, dict)
                                        and content_item.get("type") == "tool_result"
                                    ):
                                        yield {
                                            "type": "tool_response",
                                            "data": {
                                                "tool_call_id": content_item.get(
                                                    "tool_call_id", ""
                                                ),
                                                "content": content_item.get("content", ""),
                                            },
                                        }
            except Exception as e:
                # Fail-open: lehnt Gemini die eingefügte Tool-Historie ab, läuft
                # der Turn einmal ohne sie, statt dass der Kunde den Fehler sieht.
                if not (
                    gespeicherte_turns
                    and versuch < _MAX_VERSUCHE
                    and _FORMFEHLER.search(str(e))
                    and time.monotonic() - start <= _RETRY_ZEITBUDGET_S
                ):
                    raise
                print(
                    f"[tool_history] session={_session_kurz(session_id)} "
                    f"Replay abgelehnt ({type(e).__name__}), Lauf ohne Tool-Historie"
                )
                gespeicherte_turns = {}
                chat_history = [
                    SystemMessage(content=system_prompt)
                ] + convert_messages_to_langchain(messages)
                turn_basis = len(chat_history)
                continue

            # Get the final response and extract the reply
            letzte = (
                letztes_event["messages"][-1]
                if letztes_event and letztes_event.get("messages")
                else None
            )
            reply = text_aus_content(getattr(letzte, "content", ""))

            if (
                reply.strip()
                and not tool_aufgerufen
                and not angestossen
                and versuch < _MAX_VERSUCHE
                and kuendigt_nur_an(reply)
                and time.monotonic() - start <= _RETRY_ZEITBUDGET_S
            ):
                print(f"[agent] Ankündigung ohne Tool-Aufruf, Anstoß (versuch={versuch})")
                chat_history = chat_history + [
                    AIMessage(content=reply),
                    HumanMessage(content=_ANSTOSS),
                ]
                angestossen = True
                continue

            if reply.strip():
                break

            grund_letzte = auffaelliger_finish_reason(letzte)
            verstrichen = time.monotonic() - start
            print(
                f"[agent] leere Modellantwort, Versuch {versuch}/{_MAX_VERSUCHE} "
                f"finish_reason={(getattr(letzte, 'response_metadata', None) or {}).get('finish_reason')!r} "
                f"tool_calls={len(getattr(letzte, 'tool_calls', None) or [])} "
                f"nach={verstrichen:.1f}s "
                f"usage={getattr(letzte, 'usage_metadata', None)}"
            )

            if (
                grund_letzte not in _NACHFASSBARE_FINISH_REASONS
                or verstrichen > _NACHFASS_ZEITBUDGET_S
            ):
                break

            stand = list(letztes_event["messages"]) if letztes_event else chat_history
            if stand and stand[-1] is letzte and not isinstance(
                letzte, (SystemMessage, HumanMessage, ToolMessage)
            ):
                stand = stand[:-1]
            chat_history = stand + [HumanMessage(content=_NACHFASS)]
            # Ein zweiter Zug mit Thinking nur, solange er billig ist; danach
            # ohne, damit er sicher Text liefert.
            if nachgefasst or verstrichen > _RETRY_ZEITBUDGET_S:
                agent_executor = create_react_agent(model_ohne_denken, tools=tools)
            nachgefasst = True

        if nachgefasst and reply.strip():
            print(f"[agent] leere Antwort durch Nachfassen gerettet, versuch={versuch}")

        # Tool-Historie speichern, VOR dem response-yield: danach wäre sie beim
        # Abbruch durch den Client (30-s-Abort des Widgets) verloren, gerade bei
        # den langsamen, tool-lastigen Turns. Gespeichert wird, worauf die Antwort
        # aufbaut (bei Nachfassen auch die Tools des leeren Laufs); ohne
        # Antwort wird nichts erinnert, ein alter Eintrag des Turns fällt weg.
        if session_id:
            neue = letztes_event["messages"][turn_basis:] if letztes_event else []
            verlauf = _tool_verlauf(neue, tool_names) if reply.strip() else []
            tool_history.save(
                tool_history._store,
                session_id,
                identitaet,
                len(fragen),
                verlauf,
                fingerprint=fragen[-1] if fragen else "",
            )
            neue_calls = [
                tc for m in neue for tc in (getattr(m, "tool_calls", None) or [])
            ]
            if neue_calls or gespeicherte_turns:
                frueher = {
                    _tool_schluessel(tc)
                    for v in gespeicherte_turns.values()
                    for e in v
                    if e["typ"] == "ai_tool_calls"
                    for tc in e["tool_calls"]
                }
                namen = [
                    tc.get("name", "") if tc.get("name", "") in tool_names else "<unbekannt>"
                    for tc in neue_calls
                ]
                wiederholt = sum(_tool_schluessel(tc) in frueher for tc in neue_calls)
                # Messgröße der Tool-Historie: ruft ein Folgeturn trotz Replay
                # dasselbe Tool mit denselben Argumenten? Nie Argumente, nie Inhalte.
                print(
                    f"[tool_history] session={_session_kurz(session_id)} "
                    f"tools={namen} replayed_turns={len(gespeicherte_turns)} "
                    f"wiederholt={wiederholt}"
                )

        # TODO: move this to the frontend
        if not reply.strip(): 
            reply = EMPTY_ANSWER_FALLBACK

        # Extract recommendations
        recommendations.update(detect_recommendation_links(reply))

        reply = entferne_escapte_anfuehrungszeichen(reply)

        # Quellen sind Prompt, Kundennachrichten und Tool-Ergebnisse, nie eine
        # Modellantwort: sonst stuende die verschriebene Nummer selbst darin.
        quellen = "\n".join(
            text_aus_content(m.content)
            for m in (letztes_event or {}).get("messages", [])
            if isinstance(m, (SystemMessage, HumanMessage, ToolMessage))
        )
        reply = telefonnummern_angleichen(reply, quellen)

        # Genderstern escapen, Markdown -> HTML, nackte Pfade verlinken
        reply = _html(reply)

        # Yield final response
        result = {"reply": reply, "recommendations": list(recommendations)}

        yield {"type": "response", "data": result}

    except Exception as e:
        print(f"Error in agent processing: {e}")
        yield {"type": "error", "data": str(e), "error": e}


def call(
    messages: list,
    endpoint: str,
    kundenberater_name: str = "",
    kundenberater_telefon: str = "",
    is_agentur: bool = False,
    page_content: str = "",
    kunden_id: str = "",
    agentur_id: str = "",
    client_ip: str = "",
) -> str:
    """
    Main function to process messages and generate responses using LangChain/LangGraph.

    Args:
        messages: List of message dictionaries with 'role' and 'content' keys
        endpoint: Current website endpoint the user is on
        kundenberater_name: Name of the customer advisor for this trip/page
        kundenberater_telefon: Phone number of the customer advisor for this trip/page
        is_agentur: Whether the request comes from the Reisebüro/agency area
        page_content: Widget-scraped content of the current (agentur) page,
            already markdownified and capped by markdownify_page_html
        kunden_id: Validated ID of the logged-in MeinChamäleon customer
            (already through parse_kunden_id); "" outside Kunden-Modus
        agentur_id: Agenturnummer from the server-side verified binding;
            "" unless the agency is authenticated

    Returns:
        str: The reply rendered as HTML
    """
    for event in call_stream(
        messages,
        endpoint,
        kundenberater_name,
        kundenberater_telefon,
        is_agentur,
        page_content,
        kunden_id,
        agentur_id,
        client_ip=client_ip,
    ):
        if event["type"] == "response":
            return event["data"]["reply"]
        elif event["type"] == "error":
            raise event["error"]

    raise RuntimeError("No response received from the agent.")
