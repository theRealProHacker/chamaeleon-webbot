"""Der System-Prompt geht als [stabiler Kopf mit cache_control, Rest] an das Modell.

Nur Struktur: Blockzahl, wo cache_control sitzt, dass die Teile zusammen den
ganzen Prompt ergeben und dass der Kopf über Endpoint und Kunden-Modus gleich
bleibt. Keine Prompt-Inhalte.
"""

import agent
from agent_base import format_system_prompt


def _bloecke(**kwargs):
    prompt = format_system_prompt(kwargs.pop("endpoint", "/"), [], **kwargs)
    return prompt, agent._system_nachricht(prompt, kwargs.get("is_agentur", False)).content


def test_zwei_bloecke_nur_der_erste_gecacht():
    prompt, bloecke = _bloecke()
    assert isinstance(bloecke, list) and len(bloecke) == 2
    assert bloecke[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in bloecke[1]
    assert "".join(b["text"] for b in bloecke) == prompt


def test_kopf_gleich_ueber_endpoint_und_kunde():
    koepfe = {
        _bloecke(endpoint=endpoint, is_kunde=is_kunde)[1][0]["text"]
        for endpoint in ("/", "/Afrika/Namibia")
        for is_kunde in (False, True)
    }
    assert len(koepfe) == 1


def test_agentur_ebenfalls_zwei_bloecke():
    prompt, bloecke = _bloecke(is_agentur=True)
    assert len(bloecke) == 2
    assert "cache_control" in bloecke[0] and "cache_control" not in bloecke[1]
    assert "".join(b["text"] for b in bloecke) == prompt


def test_ohne_passenden_kopf_ein_string():
    prompt = "x" + format_system_prompt("/", [])
    assert agent._system_nachricht(prompt, False).content == prompt
