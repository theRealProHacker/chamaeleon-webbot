from chat_segments import segment_of_chat, segment_of_url


def test_neue_pfade_seit_umzug():
    assert segment_of_url("/mein-reisebuero/login") == "agentur"
    assert segment_of_url("/mein-chamaeleon/buchung/198082") == "meinchamaeleon"
    assert segment_of_url("/Agentur/Buchungen") == "agentur"
    assert segment_of_url("/MeinChamaeleon/Reise") == "meinchamaeleon"
    assert segment_of_url("/mein-reisebuero-test") == "allgemein"


def test_gespeichertes_allgemein_entscheidet_der_pfad_neu():
    chat = [{"role": "assistant", "url": "/mein-reisebuero", "segment": "allgemein"}]
    assert segment_of_chat(chat) == "agentur"


def test_gespeicherte_bindung_gewinnt_weiter():
    chat = [{"role": "assistant", "url": "/Afrika", "segment": "agentur"}]
    assert segment_of_chat(chat) == "agentur"
