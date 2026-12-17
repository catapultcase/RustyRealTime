import json
import runpy
import sqlite3

import pytest

from fakes import PROOF

TURN = {
    "id": "a1", "role": "assistant", "model": "qwen3.8-flash-next", "parentId": "u1",
    "output": [
        {"type": "message", "content": [{"type": "output_text", "text": "Let me look. "}]},
        {"type": "function_call", "call_id": "c1", "name": "lab_briefing", "arguments": ""},
        {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": "x" * 70000}]},
        {"type": "message", "content": [{"type": "output_text", "text": "Here it is."}, "not a part"]},
        {"type": "function_call", "call_id": "c2", "name": "search_web", "arguments": '{"q": 1}'},
        {"type": "function_call_output", "call_id": "c2", "output": "results"},
        {"type": "message", "content": [{"type": "output_text", "text": "Final answer."}]},
    ],
}
MESSAGES = {
    "u0": {"id": "u0", "role": "user", "content": "Hello", "parentId": None},
    "a0": {"id": "a0", "role": "assistant", "parentId": "u0", "content": "stale",
           "output": [{"type": "message", "content": [{"type": "output_text", "text": "Earlier reply"}]}]},
    "u1": {"id": "u1", "role": "user", "content": "Check my lab", "parentId": "a0"},
    "a1": TURN,
    "other": dict(TURN, id="other", model="other-model"),
    "plain": {"id": "plain", "role": "assistant", "model": "qwen3.8-flash-next", "parentId": "u1",
              "output": [{"type": "message", "content": [{"type": "output_text", "text": "No tools."}]}]},
}


@pytest.fixture
def webui_db(tmp_path, monkeypatch):
    path = tmp_path / "webui.db"
    db = sqlite3.connect(path)
    db.execute("create table model (id text, params text)")
    db.execute("create table chat (chat text)")
    db.execute("insert into model values (?, ?)",
               ("qwen3.8-flash-next", json.dumps({"system": "sys prompt", "reasoning_effort": "low"})))
    db.execute("insert into model values (?, ?)", ("other-model", None))
    db.execute("insert into chat values (?)", (json.dumps({"history": {"messages": MESSAGES}}),))
    db.execute("insert into chat values (?)", (json.dumps({}),))
    db.commit()
    db.close()
    opened = []
    real = sqlite3.connect

    def connect(database, **kwargs):
        opened.append((database, kwargs))
        return real(path)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return opened


def export(monkeypatch, capsys, *models):
    monkeypatch.setattr("sys.argv", ["export.py", *models])
    runpy.run_path(str(PROOF / "export.py"), run_name="__main__")
    return [json.loads(l) for l in capsys.readouterr().out.splitlines()]


def test_opens_the_database_read_only(webui_db, monkeypatch, capsys):
    export(monkeypatch, capsys)
    uri, kwargs = webui_db[0]
    assert "mode=ro" in uri and kwargs.get("uri") is True


def test_exports_a_tool_turn_as_chat_completions(webui_db, monkeypatch, capsys):
    rows = export(monkeypatch, capsys)
    assert [r["id"] for r in rows] == ["a1"]  # other model and the turn without tool calls are skipped
    row = rows[0]
    assert row["reasoning_effort"] == "low"
    assert row["tools"] == ["lab_briefing", "search_web"]
    assert row["final"] == "Final answer."
    assert row["narration"] == ["Let me look.", "Here it is."]
    m = row["messages"]
    assert m[0] == {"role": "system", "content": "sys prompt"}
    assert m[1:4] == [{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Earlier reply"},
                      {"role": "user", "content": "Check my lab"}]
    assert m[4] == {"role": "assistant", "content": "Let me look."}
    assert m[5]["tool_calls"][0] == {"id": "c1", "type": "function",
                                     "function": {"name": "lab_briefing", "arguments": "{}"}}
    assert m[6]["role"] == "tool" and m[6]["tool_call_id"] == "c1" and m[6]["content"] == "x" * 60000
    assert m[7] == {"role": "assistant", "content": "Here it is."}
    assert m[9] == {"role": "tool", "tool_call_id": "c2", "content": "results"}
    assert len(m) == 10  # the final message item is what gets replayed, so it is not in the prompt


def test_models_from_argv(webui_db, monkeypatch, capsys):
    rows = export(monkeypatch, capsys, "other-model")
    assert [r["id"] for r in rows] == ["other"]
    assert rows[0]["reasoning_effort"] is None and rows[0]["messages"][0]["content"] == ""
