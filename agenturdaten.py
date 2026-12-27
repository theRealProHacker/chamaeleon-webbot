"""Agentur-Modus Buchungsdaten — die Buchungen EINER Agentur aus TourOne.

Gegenstück zu :mod:`kundendaten`, mit demselben Zwei-Hop-Aufbau — aber Hop 1 ist
hier bereits ungewöhnlich reichhaltig:

    GET /get/buchungLeistungenListe?agenturNummer=<agtNr>   (Hop 1, timeout=8)
      └─ buchungLeistungen.{ACTION, KUNDE, TEILNEHMERS[], LEISTUNGEN[]}
           ├─ details=false → grobe Liste, NUR Hop 1
           └─ details=true  → je Buchung, nebenläufig (DETAIL_PARALLEL):
                GET /get/buchung?vorgangsNummer=…            (Hop 2)
                → Zahlstand, Flüge, Personenzahl, autoritativer Titel

Die Arbeitsteilung ist nicht willkürlich: Hop 1 liefert Reisende, Provision und
Einzelleistungen bereits mit (anders als im Kundenpfad), Hop 2 liefert
ausschließlich das, was dort fehlt. Der **Zahlstand** ist der Grund, dass es Hop 2
überhaupt gibt — „ist die Buchung bezahlt" ist eine der Kernfragen am Counter und
steht in ``buchungLeistungenListe`` nirgends.

Drei Wächter, alle nicht optional (Plan §8):

* **G2** — ``agenturNummer`` weglassen liefert HTTP 200 mit den Buchungen des
  GESAMTEN Mandanten (223.588 Stück). Deshalb geht jeder Request durch
  :func:`_agentur_get`, das an der Transportgrenze prüft. ``requests`` lässt
  ``None``-wertige Params still weg — genau der Fall, der katastrophal ist, und
  er entsteht durch Bibliotheksverhalten, nicht durch ein ``if`` von uns.
* **G3** — jede Zeile wird gegen die gebundene Agenturnummer nachgeprüft.
  Verglichen wird ``ACTION.AgenturNummer``, NICHT ``mandantAgtNr`` (das ist
  Chamäleon selbst) und nicht ``MeldeAgenturNummer`` (ein Dritter). Beide Seiten
  werden zu ``str`` normalisiert: der JSON-Typ ist nirgends garantiert, und
  dieselbe Antwort mischt Typen (``vorgangsNummer`` str, ``vorgangsId`` int).
  Ein naives ``!=`` würde bei int-Ankunft JEDE Zeile JEDER Agentur verwerfen und
  der Bot meldete „keine Buchungen" — genau das Versagen, das §7 verhindern soll.
* **G3 auf Hop 2** — ``/get/buchung`` kennt KEINEN Agenturfilter, es ist über die
  bloße ``vorgangsNummer`` adressiert (derselbe Endpunkt, den auch der Kundenpfad
  benutzt). Dass die Nummer aus einer bereits G3-geprüften Hop-1-Zeile stammt,
  ist die einzige Bindung an die Agentur — und genau deshalb wird sie an der
  Rückgabe unabhängig nachgeprüft: ``buchung.agtNr`` muss die gebundene Nummer
  sein. Auch hier ``mandantAgtNr`` NICHT vergleichen; das ist der Mandant und
  passt nie. Verwirft dieser Check etwas, ist das kein Leerzustand, sondern eine
  Bug- oder Angriffssignatur: der Block entfällt, es wird laut geloggt, und die
  Antwort sagt, dass Details fehlen.

Die Sammelregeln über ``LEISTUNGEN[]`` sind gemessen, nicht geraten — 15
Agenturen, 486 Buchungen, 2131 Einträge (docs/agentur-modus-plan.md §3.3). Die
wichtigste: **``VonDatum``/``BisDatum`` sind ``DDMMYY``** und damit lexikalisch
unsortierbar. Wer sie in :func:`kundendaten.select` steckt, vergleicht
``"030326" >= "2026-08-02"`` — immer falsch, jede Reise landet in „vergangen",
``auswahl="kommende"`` liefert leer, und ``fmt_datum`` zeigt dem Nutzer die
Rohziffern. Es wird ausschließlich ``leistungVonDat``/``leistungBisDat``
gelesen (``YYYY-MM-DD HH:MM:SS``).
"""

from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from langchain_core.tools import tool

from kundendaten import (
    _buchung_roh,
    buchung_titel,
    flug_zeile,
    fmt_datum,
    fmt_euro,
    heute_berlin,
    ist_storniert,
    personen_text,
    status_text,
    select,
    zahlstand_zeilen,
    zeit_marker,
)
from travel_index import _tourone_get, get_titel_for_code

import unterlagen

TIMEOUT = 8

# Ab wie vielen Buchungen ``details=true`` verweigert wird. Die bindende
# Schranke ist die PROMPTGRÖSSE, nicht die Requestzahl: eine voll gerenderte
# Buchung misst ~250 Zeichen gegen ~90 für eine grobe — bei den beobachteten 191
# Buchungen der Unterschied zwischen ~4k und ~12k Tokens, und die eine gefragte
# Buchung ertrinkt unter 190 anderen. Dass der Deckel nebenbei auch die Hop-2-
# Requests begrenzt, ist ein Nebeneffekt; er stand schon hier, als es Hop 2 in
# diesem Modul nicht gab.
#
# Bewusst anders als im Kundenpfad, der seit dem 30.07.2026 UNGEDECKELT ist: ein
# Kunde hat eine Handvoll eigener Buchungen, eine Agentur bis zu 191 fremder.
DETAIL_ROW_CAP = 25

# Gleichzeitige Hop-2-Requests gegen TourOne. Wie im Kundenpfad: begrenzt die
# Last, nicht die Sichtbarkeit — wie viele Buchungen im Detail erscheinen,
# entscheidet allein DETAIL_ROW_CAP. Bei ~0,13s je Hop 2 (Plan §3) bleiben die
# maximal 25 Buchungen so unter einer halben Sekunde statt über drei.
DETAIL_PARALLEL = 8

# Die Anforderung, die die gebuchte REISE bezeichnet (gemessen: erster Eintrag
# bei 422/486 Buchungen, längste Zeitspanne bei 391/486). Alle anderen Codes
# sind Zusatzleistungen: T=Transfer, F=Flug, V=Versicherung, RF=Rail&Fly,
# FO=Regenwald-Spende, X=Storno/Gebühren, …
REISE_ANFORDERUNG = "P"

# LeistungsBezeichnungen, die eine Produktlinie benennen statt einer Reise.
# Gemessen auf 86 von 436 Buchungen mit P-Eintrag — ohne den Index-Fallback
# hießen sie alle „Erlebnis-Reise".
_GENERISCHE_TITEL = {
    "Erlebnis-Reise",
    "Genießer-Reise",
    "Landaufenthalt",
    "Reise",
}

KEINE_BUCHUNGEN_TEXT = (
    "Zu dieser Agentur finde ich aktuell keine Buchungen im System."
)
FEHLER_TEXT = (
    "Die Buchungsdaten sind gerade nicht abrufbar. Bitte versuche es später "
    "noch einmal."
)
# Zeilen rein, null Zeilen raus ist eine Bug-Signatur, keine leere Agentur — die
# vierte Fehlerbedingung (Plan §7). Sie als Leerzustand zu rendern ist der Weg,
# auf dem sich ein Typwechsel oder eine Feldumbenennung monatelang versteckt.
G3_FEHLER_TEXT = FEHLER_TEXT


def _agentur_get(path: str, params: dict):
    """Authentifizierter GET, der ohne belegte ``agenturNummer`` gar nicht erst rausgeht.

    G2 an der Transportgrenze statt als Assert oben in der Funktion: ``requests``
    verwirft ``None``-wertige Params still, sodass ein durchgerutschtes ``None``
    den ungefilterten Mandanten-Abruf auslöst. Hier ist es unmöglich, weil kein
    Request ohne die Prüfung gebaut werden kann.
    """
    agt = params.get("agenturNummer")
    if not isinstance(agt, str) or not agt.strip():
        raise ValueError("agenturNummer fehlt oder ist leer — Abruf verweigert (G2)")
    return _tourone_get(path, params, timeout=TIMEOUT)


def _rows(page: object) -> list[dict]:
    """``{"0": {...}, "1": {...}, "anzahl": N}`` → Liste. Objekt, kein Array."""
    if isinstance(page, dict):
        return [v for k, v in page.items() if k.isdigit() and isinstance(v, dict)]
    if isinstance(page, list):
        return [r for r in page if isinstance(r, dict)]
    return []


def _leistungen(bl: dict) -> list[dict]:
    return [e for e in (bl.get("LEISTUNGEN") or []) if isinstance(e, dict)]


def _reise_eintraege(leistungen: list[dict]) -> list[dict]:
    """ALLE P-Einträge, nicht nur der erste — gemessen 2026-08-03.

    Eine Buchung kann mehrere Reisen tragen: 284 Buchungen / 12 Agenturen ergaben
    367 P-Einträge auf 260 Buchungen mit P (1,41 je Buchung). **65 Buchungen (25%)
    haben mehr als einen, und bei 45 davon (69%) sind die Zeiträume VERSCHIEDEN** —
    es sind echte Reiseabschnitte, keine Teilnehmer-Dubletten.

    Nur den ersten zu nehmen (so stand es hier bis zum Review) rendert auf ~17%
    aller Buchungen den Zeitraum EINES Abschnitts als den der ganzen Reise. Der
    Fehler wirft nichts und sieht plausibel aus: die Reise ist einfach zu kurz.

    ``LeistungsStatus`` weicht dagegen nie zwischen den P-Einträgen ab (0 von 65),
    deshalb bleibt die Statusregel unverändert konservativ.
    """
    return [e for e in leistungen if e.get("Anforderung") == REISE_ANFORDERUNG]


def _text(value: object) -> str:
    """Ein Freitextfeld der API → eine einzeilige, ungefährliche Zeichenkette.

    Zwei Aufgaben, beide nicht kosmetisch:

    * ``str()`` VOR ``strip()``. Der JSON-Typ ist nirgends zugesichert; käme eine
      Zahl statt eines Strings, schlüge ``.strip()`` mit AttributeError auf —
      außerhalb des ``try`` in :func:`fetch_buchungen_text`, also entgegen dessen
      Zusage „Wirft nie".
    * **Zeilenumbrüche raus.** Die Tool-Antwort ist zeilenorientiert und das Modell
      liest sie als belegte Tatsachen. Ein ``\\n`` in einem Namen oder einer
      Leistungsbezeichnung fälscht sonst eigene Zeilen — ein zweites
      „- Gesamtpreis: …" oder „- Status: …" ist für das Modell nicht von einer
      echten Zeile zu unterscheiden. Die Reichweite endet an der eigenen Agentur
      (das Tool nimmt keine Agenturnummer entgegen), aber sie reicht für eine
      falsche Aussage über den Zahlstand.
    """
    if value is None:
        return ""
    return " ".join(str(value).split())


def _tag(value: object) -> str:
    """``leistungVonDat`` → ``YYYY-MM-DD``; alles andere → "".

    Liest NUR die ISO-Felder. ``VonDatum`` ist ``DDMMYY`` und darf hier nie
    ankommen — siehe Modul-Docstring.
    """
    return value[:10] if isinstance(value, str) and len(value) >= 10 else ""


def _euro(value: object) -> str:
    """Betragsstring der Agentur-API → deutsches Euro-Format; "" wenn keiner.

    Alle Preisfelder kommen hier als STRING an, nicht als Zahl (gemessen §3.3) —
    ``fmt_euro`` lehnt Strings zu Recht ab (im Kundenpfad schützt genau das vor
    einem print_r-„Array"), also wird hier konvertiert statt dort gelockert.
    Format ist maschinell: ``4200.00``, ``4200``, ``0``, auch negativ
    (``-100.50`` bei Ermäßigungen), gelegentlich leer.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return fmt_euro(value)
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        return fmt_euro(float(value.strip()))
    except ValueError:
        return ""


def _titel(reise: dict | None) -> str:
    """Reisetitel nach der gemessenen Kette (§3.3, Regel 3).

    Bezeichnung → Index über den Reisecode → generische Bezeichnung → Notnagel.
    Gemessen 303 / 116 / 6 / 11 von 436. Ohne den Index-Schritt trügen 133
    Buchungen (27%) „Erlebnis-Reise" oder gar nichts.
    """
    if reise is None:
        return "diese Reise"
    bez = reise.get("LeistungsBezeichnung")
    bez = bez.strip() if isinstance(bez, str) else ""
    if bez and bez not in _GENERISCHE_TITEL:
        return bez
    # get_titel_for_code ist ein nicht-blockierender Blick in eine bereits
    # gebaute Map (travel_index.py:794-810) und kostet keinen Request.
    code = reise.get("Leistung")
    titel = get_titel_for_code(code) if isinstance(code, str) else ""
    return titel or bez or "diese Reise"


def _normalise_row(row: dict, agentur_id: str) -> dict | None:
    """Eine Hop-1-Zeile → flaches Dict, oder ``None`` wenn G3 sie verwirft.

    Die Datums-, Titel- und Statusregeln stammen aus der Messung in
    docs/agentur-modus-plan.md §3.3.
    """
    bl = row.get("buchungLeistungen")
    if not isinstance(bl, dict):
        return None
    action = bl.get("ACTION") if isinstance(bl.get("ACTION"), dict) else {}

    # G3 — beide Seiten als str. Der JSON-Typ ist nirgends zugesichert.
    zeilen_agt = action.get("AgenturNummer")
    if str(zeilen_agt).strip() != str(agentur_id).strip():
        return None

    leistungen = _leistungen(bl)
    reisen = _reise_eintraege(leistungen)
    # Der erste P-Eintrag benennt die Reise. Bei mehreren Abschnitten ist das der
    # erste Abschnitt — für den Titel richtig, für den ZEITRAUM nicht (s.u.).
    reise = reisen[0] if reisen else None

    # Regel 1: die Spanne über ALLE P-Einträge; ohne P-Eintrag min/max über alles.
    # NICHT pauschal min/max über alle Leistungen — Versicherungen,
    # Regenwald-Spenden und Gutscheine tragen Daten ohne Reisebedeutung und weiten
    # das Fenster falsch (41/436). Über die P-Einträge zu spannen tut das nicht:
    # jeder von ihnen IST Reise (gemessen 2026-08-03, siehe _reise_eintraege).
    spanne = reisen or leistungen
    vons = [d for d in (_tag(e.get("leistungVonDat")) for e in spanne) if d]
    biss = [d for d in (_tag(e.get("leistungBisDat")) for e in spanne) if d]
    von, bis = (min(vons) if vons else ""), (max(biss) if biss else "")

    # Regel 4: der Status der P-Einträge gewinnt. Ein „alle XX"-Test über ALLE
    # Leistungen meldete 6 von 436 stornierten Reisen als aktiv (Reise storniert,
    # Restposten offen) — deshalb nur über die P-Einträge. Zwischen ihnen weicht
    # der Status nie ab (0 von 65 Mehrfach-P-Buchungen), `all` ist also
    # gleichbedeutend mit der alten Erste-P-Regel und die konservativere Form.
    if reisen:
        storniert = all(ist_storniert(e.get("LeistungsStatus")) for e in reisen)
    else:
        stati = [e.get("LeistungsStatus") for e in leistungen]
        storniert = bool(stati) and all(ist_storniert(s) for s in stati)

    kunde = bl.get("KUNDE") if isinstance(bl.get("KUNDE"), dict) else {}
    teilnehmer = [t for t in (bl.get("TEILNEHMERS") or []) if isinstance(t, dict)]

    return {
        "vorgang": row.get("vorgangsNummer") or action.get("VorgangsNummer") or "",
        "titel": _titel(reise),
        "vonDat": von,
        "bisDat": bis,
        "storniert": storniert,
        # Whitelist (§6): der NAME des Bestellers, nie Straße/PLZ/Ort/Telefon.
        # str() vor strip(): der JSON-Typ ist nirgends zugesichert, und eine Zahl
        # statt eines Strings würde hier mit AttributeError aufschlagen — AUSSERHALB
        # des try in fetch_buchungen_text, also entgegen dessen „Wirft nie".
        "kunde": _text(kunde.get("VornameTitel")),
        # GEMESSEN 2026-08-03 (284 Buchungen / 12 Agenturen): AgenturCommission ist
        # ein EURO-BETRAG, kein Prozentsatz. 280/280 stimmen exakt mit der Summe der
        # LEISTUNGEN[].AgenturCommissionPreis überein (max. 1 Cent Rundung); der
        # Median des Verhältnisses zu GesamtPreis ist 0,10 bei einem Median-
        # AgenturCommissionProzent von 10,00. Typ ist str (280) bzw. None (4) —
        # beides deckt _euro ab. Damit ist die Euro-Formatierung unten belegt und
        # nicht geraten; sie fiel im Review genau deshalb auf, weil §3.3 nur
        # LEISTUNGEN[] vermessen hatte und ACTION nie.
        "provision": action.get("AgenturCommission"),
        "gesamtpreis": action.get("GesamtPreis"),
        # D9: Mitreisende sind für Agenturen bewusst DRIN — anders als im
        # Kundenpfad (kundendaten.py sagt „Bewusst DRAUSSEN: Mitreisende-PII").
        # Die Asymmetrie ist gewollt und darf nicht in eine Richtung
        # vereinheitlicht werden: die Agentur hat die Buchung selbst angelegt.
        "teilnehmer": [n for n in (_text(t.get("Name")) for t in teilnehmer) if n],
        "leistungen": [
            {
                "bezeichnung": _text(e.get("LeistungsBezeichnung")),
                "von": _tag(e.get("leistungVonDat")),
                "bis": _tag(e.get("leistungBisDat")),
                "storniert": ist_storniert(e.get("LeistungsStatus")),
            }
            for e in leistungen
        ],
    }


def _overview_zeile(b: dict, heute: str, ist_naechste: bool = False) -> str:
    """Eine grobe Zeile je Buchung — Titel, Zeitraum, Nummer, Besteller."""
    teile = [f'„{b["titel"]}"']
    von, bis = b["vonDat"], b["bisDat"]
    if von:
        teile.append(f"({fmt_datum(von)}" + (f" – {fmt_datum(bis)})" if bis else ")"))
    teile.append(f"Buchungsnummer {b['vorgang']}")
    if b["kunde"]:
        teile.append(b["kunde"])
    if b["storniert"]:
        teile.append("storniert")
    else:
        marker = zeit_marker(von, bis, heute)
        if ist_naechste and marker == "kommend":
            marker = "nächste Reise"
        if marker:
            teile.append(marker)
    return "- " + " · ".join(teile)


def _hop2_alle(ausgewaehlt: list) -> list:
    """Hop 2 für jede ausgewählte Buchung, nebenläufig, in Eingangsreihenfolge.

    Ein Fehler je Buchung wird zu ``None`` und lässt die übrigen unberührt — eine
    einzelne kaputte Buchung darf nicht die ganze Antwort kosten. Nebenläufig aus
    demselben Grund wie im Kundenpfad: sequenziell wäre die Wartezeit linear in
    der Buchungszahl.
    """
    if not ausgewaehlt:
        return []

    def hole(b: dict):
        try:
            return _buchung_roh(b["vorgang"])
        except Exception as e:
            print(f"[agenturdaten] buchung lookup failed: {type(e).__name__}")
            return None

    if len(ausgewaehlt) == 1:  # kein Pool für einen einzelnen Request
        return [hole(ausgewaehlt[0])]
    with ThreadPoolExecutor(max_workers=min(DETAIL_PARALLEL, len(ausgewaehlt))) as pool:
        return list(pool.map(hole, ausgewaehlt))


def _hop2_freigeben(detail: object, agentur_id: str) -> dict | None:
    """G3 auf Hop 2 — die Detailantwort gehört dieser Agentur, oder sie entfällt.

    ``/get/buchung`` hat keinen Agenturfilter; die einzige Bindung ist, dass die
    ``vorgangsNummer`` aus einer bereits geprüften Hop-1-Zeile stammt. Diese
    Prüfung macht sie unabhängig nachweisbar.

    Verglichen wird ``agtNr``, NIEMALS ``mandantAgtNr`` — das ist Chamäleon
    selbst und würde die Buchung jeder beliebigen Agentur durchwinken.

    Fehlt ``agtNr``, wird ebenfalls verworfen: ``str(None) != "12345"``. Das ist
    Absicht. Würde TourOne das Feld umbenennen, verschwänden die Detailblöcke
    hörbar (Log + Hinweis in der Antwort), statt ungeprüft weiterzulaufen.
    """
    if not isinstance(detail, dict):
        return None
    if str(detail.get("agtNr")).strip() != str(agentur_id).strip():
        print(
            "[agenturdaten] G3 (Hop 2): agtNr weicht von der gebundenen "
            "Agenturnummer ab — Detailblock verworfen"
        )
        return None
    return detail


def _detail_block(b: dict, detail: dict | None, heute: str) -> str:
    """Ein Detailblock je Buchung: Hop-1-Inhalt, um Hop 2 ergänzt.

    ``detail=None`` (Abruf fehlgeschlagen oder G3 verworfen) kostet nur den
    Zahlstand-, Flug- und Personenteil — der Block bleibt. Bewusst anders als im
    Kundenpfad, wo eine Buchung ohne Hop 2 komplett entfällt: dort trägt Hop 1
    fast nichts, hier trägt er Titel, Zeitraum, Besteller, Reisende, Preis,
    Provision und Einzelleistungen. Die alle wegen eines fehlenden Zahlstands zu
    unterschlagen wäre schlechter als die Lücke zu benennen.
    """
    detail = detail or {}
    # Hop 2 hat den autoritativen Titel; die gemessene Kette aus _titel ist der
    # Notnagel, wenn beschreibungen auch dort leer ist.
    titel = buchung_titel(detail, b["titel"])
    kopf = f'Buchung {b["vorgang"]} — „{titel}"'
    if b["vonDat"] and b["bisDat"]:
        kopf += f" ({fmt_datum(b['vonDat'])} – {fmt_datum(b['bisDat'])})"
    zeilen = [kopf + ":"]
    # Hop 1 leitet den Status aus dem P-Eintrag ab (gemessene Regel 4), Hop 2
    # trägt ihn auf Buchungsebene. Storniert ist storniert, sobald eine der
    # beiden Quellen das sagt — aber nur bei XX: AN/OP/RQ sind lebende, nur noch
    # nicht bestätigte Buchungen (siehe kundendaten._STATUS_TEXT), und ein
    # fehlendes Hop-2-Feld darf ohnehin keine Buchung stornieren.
    storniert = b["storniert"]
    status = detail.get("status")
    hat_status = isinstance(status, str) and status.strip()
    if hat_status:
        storniert = storniert or ist_storniert(status)
    # Den Klartext nur aus Hop 2 ziehen, wo der Code auf Buchungsebene steht;
    # ohne ihn bleibt es bei der binären Hop-1-Aussage.
    if storniert:
        text = "storniert"
    elif hat_status:
        text = status_text(status)
    else:
        text = "gebucht"
    zeilen.append("- Status: " + text)
    if b["kunde"]:
        zeilen.append(f"- Besteller: {b['kunde']}")
    if b["teilnehmer"]:
        zeilen.append(f"- Reisende: {', '.join(b['teilnehmer'])}")
    # Aus Hop 2, und nicht aus den Namen ableitbar: die Aufteilung in
    # Erwachsene/Kinder/Kleinkinder, an der die Preise hängen.
    pers = personen_text(detail)
    if pers:
        zeilen.append(f"- Personen: {pers}")

    # Zahlstand und Flüge nur bei aktiver Buchung — bei einer stornierten Reise
    # sind offene Beträge und Flugzeiten irreführend (Regel aus dem Kundenpfad).
    zahlstand = [] if storniert else zahlstand_zeilen(detail)
    # zahlstand_zeilen rendert den Gesamtpreis aus Hop 2 (``preis``). Dann darf
    # der aus Hop 1 (``ACTION.GesamtPreis``) nicht ein zweites Mal daneben
    # stehen — zwei „Gesamtpreis"-Zeilen sind für das Modell zwei Tatsachen.
    if not any(z.startswith("- Gesamtpreis:") for z in zahlstand):
        preis = _euro(b["gesamtpreis"])
        if preis:
            zeilen.append(f"- Gesamtpreis: {preis}")
    zeilen.extend(zahlstand)
    provision = _euro(b["provision"])
    if provision:
        zeilen.append(f"- Provision: {provision}")
    if detail and not storniert:
        fluege = [f for f in detail.get("flugdaten") or [] if isinstance(f, dict)]
        if fluege:
            fluege.sort(key=lambda f: (f.get("rang") or 0, str(f.get("abflug") or "")))
            zeilen.extend(flug_zeile(f) for f in fluege)
        else:
            # Nur sagbar, wenn Hop 2 wirklich geantwortet hat. Nach einem
            # fehlgeschlagenen Abruf wäre „noch nicht eingebucht" eine
            # Behauptung über Daten, die wir gar nicht gesehen haben.
            zeilen.append("- Flüge: noch nicht eingebucht (Flugdaten stehen in der Regel ca. 10 Monate vor Abreise fest; dann bekommt das Reisebüro eine neue Rechnung mit den Flugdaten)")
    posten = [
        "  · "
        + p["bezeichnung"]
        + (f" ({fmt_datum(p['von'])} – {fmt_datum(p['bis'])})" if p["von"] else "")
        + (" — storniert" if p["storniert"] else "")
        for p in b["leistungen"]
        if p["bezeichnung"]
    ]
    if posten:
        zeilen.append("- Leistungen:")
        zeilen.extend(posten)
    # Dieselben Dokumente wie im Kundenpfad — die Agentur sieht sie ohnehin im
    # Agenturbereich („Buchungen & Dokumente“). Storniert: keine (auch per Hop 1).
    if detail and not storniert:
        zeilen.extend(unterlagen.dokumente_zeilen(detail, heute))
    return "\n".join(zeilen)


def fetch_buchungen_text(
    agentur_id: str, auswahl: str = "alle", anzahl: int = 0, details: bool = False
) -> str:
    """Hole und formatiere die Buchungen dieser Agentur. Wirft nie."""
    try:
        page = _agentur_get(
            "/get/buchungLeistungenListe", {"agenturNummer": agentur_id}
        )
    except Exception as e:
        # ~1–2% der eingeloggten Agenturen scheitern hier hart und dauerhaft
        # (§3). Das MUSS als „gerade nicht abrufbar" ankommen, nie als „keine
        # Buchungen" — sonst schließt der Reiseprofi, es gäbe sie nicht.
        print(f"[agenturdaten] buchungLeistungenListe failed: {type(e).__name__}")
        return FEHLER_TEXT

    roh = _rows(page)
    if not roh:
        return KEINE_BUCHUNGEN_TEXT

    alle = [n for n in (_normalise_row(r, agentur_id) for r in roh) if n]
    if not alle:
        # Zeilen rein, null Zeilen raus: Bug-Signatur, kein Leerzustand.
        print(
            f"[agenturdaten] G3 verwarf ALLE {len(roh)} Zeilen — "
            "AgenturNummer-Abgleich fehlgeschlagen"
        )
        return G3_FEHLER_TEXT

    heute = heute_berlin()
    ausgewaehlt = select(alle, auswahl, anzahl, heute)
    if not ausgewaehlt:
        return f'In der Auswahl „{auswahl}" finde ich keine Buchung.'

    if details and len(ausgewaehlt) > DETAIL_ROW_CAP:
        # Verweigerung, auf die der Nutzer reagieren kann — keine stille Kürzung.
        return (
            f"Die Auswahl umfasst {len(ausgewaehlt)} Buchungen; die Detailansicht "
            f"zeige ich bis {DETAIL_ROW_CAP}. Grenze bitte mit auswahl "
            '(„kommende"/„vergangene") oder anzahl weiter ein.'
        )

    if not details:
        naechste = next(
            (
                i
                for i, b in enumerate(ausgewaehlt)
                if not b["storniert"]
                and zeit_marker(b["vonDat"], b["bisDat"], heute) == "kommend"
            ),
            None,
        )
        zeilen = [
            _overview_zeile(b, heute, ist_naechste=(i == naechste))
            for i, b in enumerate(ausgewaehlt)
        ]
        return "Buchungen dieser Agentur:\n" + "\n".join(zeilen)

    details_fehlen = False
    bloecke = []
    for b, roh_detail in zip(ausgewaehlt, _hop2_alle(ausgewaehlt)):
        detail = _hop2_freigeben(roh_detail, agentur_id)
        details_fehlen = details_fehlen or detail is None
        bloecke.append(_detail_block(b, detail, heute))

    text = "Buchungen dieser Agentur im Detail:\n\n" + "\n\n".join(bloecke)
    if details_fehlen:
        # Teilerfolg ehrlich benennen. Ohne diesen Satz liest sich ein Block
        # ohne Zahlstand wie „nichts bezahlt, keine Flüge" statt wie „gerade
        # nicht abrufbar" — dieselbe Verwechslung, die §7 für die ganze Liste
        # verhindert, nur eine Ebene tiefer.
        text += (
            "\n\n(Zu einzelnen Buchungen konnte ich gerade keine Zahlungs- und "
            "Flugdaten laden. Die Angaben dazu fehlen oben, sie sind nicht leer.)"
        )
    return text


def vorgangsnummern(agentur_id: str) -> list[str] | None:
    """Die Vorgangsnummern DIESER Agentur. ``None`` heißt Ausfall, ``[]`` keine.

    Geht durch dieselben Wächter wie ``fetch_buchungen_text`` — ``_agentur_get``
    (G2) und ``_normalise_row`` (G3) —, ist also genau die Menge, über die die
    Agentur schon heute Auskunft bekommt. Existiert, damit eine vom Modell
    genannte Vorgangsnummer dagegen geprüft werden kann: ohne diese Prüfung
    adressiert ``/get/buchung`` jede Buchung des ganzen Mandanten.
    """
    try:
        page = _agentur_get(
            "/get/buchungLeistungenListe", {"agenturNummer": agentur_id}
        )
    except Exception as e:
        print(f"[agenturdaten] buchungLeistungenListe failed: {type(e).__name__}")
        return None
    roh = _rows(page)
    if not roh:
        return []
    # str(), nicht roh: der JSON-Typ ist nirgends zugesichert und dieselbe
    # Antwort mischt ihn (vorgangsNummer str, vorgangsId int, siehe G3 oben).
    # Als int verglichen fiele jede genannte Nummer durch die Prüfung, und der
    # int-Fallback flöge dann in der Regex-Prüfung des Aufrufers.
    return [
        str(n["vorgang"]) for n in (_normalise_row(r, agentur_id) for r in roh) if n
    ]


def make_buchungen_agentur_tool(agentur_id: str):
    """Baue das Buchungs-Tool, per Closure an genau diese Agentur gebunden.

    Das Tool nimmt Selektor-Parameter, aber NIE die Agenturnummer: das Modell
    darf wählen, WELCHE der eigenen Buchungen und in welcher Tiefe — nie, WESSEN
    Daten geholt werden. Prompt Injection kann so keine Agenturgrenze
    überschreiten.
    """

    @tool
    def buchungen_agentur_tool(
        auswahl: Literal["alle", "kommende", "vergangene"] = "alle",
        anzahl: int = 0,
        details: bool = False,
    ) -> str:
        """Ruft die Buchungen der eingeloggten Agentur aus dem Buchungssystem ab.

        Nur verwenden, wenn nach Buchungen/Reisen DIESER Agentur gefragt wird —
        z.B. „Welche Buchungen haben wir?", „Was hat Familie Müller gebucht?",
        „Wie hoch ist unsere Provision?", „Wer reist bei Vorgang 4711 mit?".

        auswahl: „alle" (Standard), „kommende" (laufende + zukünftige) oder
          „vergangene".
        anzahl: 0 = alle der Auswahl; sonst nur die N relevantesten (bei
          „alle"/„kommende" die zeitlich nächsten, bei „vergangene" die
          neuesten). Welche die nächste Reise ist, musst du NICHT aus der
          Reihenfolge erschließen — genau diese Zeile ist markiert.
        details: false = grobe Liste (Titel, Zeitraum, Buchungsnummer,
          Besteller). true = Detailansicht, zusätzlich mit Reisenden,
          Personenzahl, Gesamtpreis, Zahlstand (Anzahlung,
          Restzahlung), Provision, Flügen, Einzelleistungen und den
          Dokumenten der Buchung mit Links (Reiseunterlagen, Rechnung,
          Ausfüllhilfen …) samt Link zu den aktuellen Einreisebestimmungen.
          details=true ist deutlich teurer und die Ausgabe deutlich länger:
          hol immer erst die grobe Liste und fasse dann mit auswahl/anzahl
          eingegrenzt nach. Ob eine Buchung bezahlt ist, steht NUR in der
          Detailansicht.
        Stornierte Buchungen sind mit dabei und in beiden Ansichten als
          „storniert" gekennzeichnet.
        Die Antwort beginnt mit der Agenturnummer der eingeloggten Agentur —
          das ist die EINZIGE Quelle dafür. Leite sie nie aus einer
          Buchungsnummer ab.
        """
        # Die Agenturnummer steht bewusst NICHT im System-Prompt (gleiche Regel
        # wie für die kunden_id, agent_base.py:703-705). Ohne sie hier hat das
        # Modell aber keinen belegten Wert und erfindet einen: gemessen
        # 2026-08-02 antwortete es auf „Wie lautet unsere Agenturnummer?" mit
        # der ersten BUCHUNGSNUMMER aus der Liste. Falsch und selbstsicher ist
        # schlechter als die Verweigerung — und §6a sagt ohnehin, dass eine
        # verifizierte Session die Antwort auf genau diese Frage IST.
        # Über den Tool-Output ist sie belegt statt geraten, und sie erreicht
        # nur die Agentur, der sie ohnehin gehört.
        return f"Agenturnummer: {agentur_id}\n\n" + fetch_buchungen_text(
            agentur_id, auswahl, anzahl, details
        )

    return buchungen_agentur_tool
