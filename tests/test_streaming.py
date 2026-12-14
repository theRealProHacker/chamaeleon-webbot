"""
Test script for the streaming chatbot functionality
"""

import os
import sys

import common as _
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

import agent
from agent import call_stream


@pytest.mark.skipif(
    os.getenv("RUN_STREAM_LIVE") != "1",
    reason="ruft das Modell live auf - RUN_STREAM_LIVE=1 setzen",
)
def test_streaming(message: str = ""):
    """Test the streaming functionality"""
    messages = [
        {
            "role": "user",
            "content": message or "Hallo! Kannst du mir etwas über Namibia erzählen?",
        }
    ]

    print("=" * 50)

    try:
        for event in call_stream(messages, "/", "", ""):
            print(f"Event: {event['type']}")
            if event["type"] == "status":
                print(f"Status: {event['data']}")
            # elif event['type'] == 'response':
            #     print(f"Response: {event['data']['reply'][:100]}...")
            #     if event['data'].get('recommendations'):
            #         print(f"Recommendations: {event['data']['recommendations']}")
            elif event["type"] == "error":
                print(f"Error: {event['data']}")
            print("-" * 30)
    except Exception as e:
        print(f"Error during streaming: {e}")
        import traceback

        traceback.print_exc()


# --- partial-Events, offline ---------------------------------------------------


class _Executor:
    """Stubbt den Graph mit vorgegebenen Stream-Items."""

    def __init__(self, items):
        self.items = items

    def stream(self, _state, stream_mode="values"):
        yield from self.items


def _events(monkeypatch, items):
    monkeypatch.setattr(agent, "create_react_agent", lambda *a, **kw: _Executor(items))
    return list(call_stream([{"role": "user", "content": "Hallo"}], "/"))


def _antwort(text):
    return {"messages": [HumanMessage(content="Hallo"), AIMessage(content=text)]}


def test_partial_vor_response(monkeypatch):
    text = "Hallo **Welt**, schön dass du da bist [Link](/x"
    events = _events(
        monkeypatch,
        [
            ("messages", (AIMessageChunk(content=text, id="a"), {})),
            ("values", _antwort("Hallo **Welt**, schön dass du da bist.")),
        ],
    )
    typen = [e["type"] for e in events]
    assert typen == ["partial", "response"], typen
    vorschau = events[0]["data"]["reply"]
    assert "<strong>" in vorschau
    assert "[Link" not in vorschau


def test_partial_neue_id_ersetzt_den_text(monkeypatch):
    events = _events(
        monkeypatch,
        [
            ("messages", (AIMessageChunk(content="Ich schaue kurz nach, Moment.", id="a"), {})),
            ("messages", (AIMessageChunk(content="Die Gruppen haben maximal 12 Gäste.", id="b"), {})),
            ("values", _antwort("Die Gruppen haben maximal 12 Gäste.")),
        ],
    )
    partials = [e["data"]["reply"] for e in events if e["type"] == "partial"]
    assert len(partials) == 2, events
    assert "12 Gäste" in partials[1]
    assert "schaue" not in partials[1]
    assert events[-1]["type"] == "response"


def test_partial_entfaellt_bei_reinem_dict_stub(monkeypatch):
    events = _events(monkeypatch, [_antwort("Die Gruppen haben maximal 12 Gäste.")])
    typen = [e["type"] for e in events]
    assert "partial" not in typen
    assert typen[-1] == "response"
    assert "12 Gäste" in events[-1]["data"]["reply"]


if __name__ == "__main__":
    if len(sys.argv) > 1:
        test_message = sys.argv[1]
        test_streaming(test_message)
    else:
        test_streaming()
