import common as _  # noqa: F401  (adds repo root to sys.path)

import time

import session_binding


def test_bind_raeumt_abgelaufene_bindungen_anderer_sessions_weg():
    store = session_binding.new_store(60)
    session_binding.bind(store, "alt", "K1")
    store["bindings"]["alt"] = ("K1", time.time() - 1)
    gen = session_binding.begin(store, "neu")
    assert session_binding.commit(store, "neu", "K2", gen)
    assert list(store["bindings"]) == ["neu"]
