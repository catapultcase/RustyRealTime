import json

import pytest

from fakes import closed_port_url, load, run_script, sse

replay = load("replay")


@pytest.mark.parametrize("text, ends", [
    ("", []),
    ("No end yet", []),
    ("One. Two", [4]),
    ("One. Two! Three? ", [4, 9, 16]),
    ('He said "hi." Then left.', [13]),
    ("Wait… really", [5]),
    ("Line one\nline two\n", [9, 18]),
    ("Narration.\n\n\n", [10]),  # blank lines after a sentence are not more sentences
    ("\n\nStart", []),
    ("v1.2 is out", []),  # a dot inside a token is not a sentence end
])
def test_sentences_done(text, ends):
    assert replay.sentences_done(text) == ends


def test_commit_at_waits_for_sentences_and_chars():
    deltas = [(0.1, "First one."), (0.2, " Second"), (0.3, " one."), (0.4, " Third.")]
    assert replay.commit_at(deltas, (1, 0)) == 0.2  # the period counts once whitespace follows it
    assert replay.commit_at(deltas, (2, 0)) == 0.4
    assert replay.commit_at(deltas, (2, 200)) is None
    assert replay.commit_at([], (1, 0)) is None


def test_leaks_ignores_the_items_own_final_sentence():
    # The item ends where the tool call starts, so its last sentence never had text after it.
    assert not replay.leaks("Let me check that.", (1, 0))
    assert replay.leaks("Let me check that. Then the next.", (1, 0))
    assert not replay.leaks("Let me check that. Then the next.", (2, 0))
    assert not replay.leaks("Short. Then the next.", (1, 50))


def test_replay_times_reasoning_and_content(http):
    http.chat.append({"chunks": sse({"reasoning_content": "thinking"}, {"content": "Hello."}, {"content": " World."})})
    turn = {"id": "t1", "model": "m", "messages": [{"role": "user", "content": "hi"}], "tools": ["search_web"],
            "reasoning_effort": "low"}
    out = replay.replay(turn, http.url)
    assert out["id"] == "t1"
    assert [d for _, d in out["deltas"]] == ["Hello.", " World."]
    assert out["first_reason"] is not None and out["first_content"] >= out["first_reason"]
    body = http.chat_bodies()[0]
    assert body["stream"] is True and body["tool_choice"] == "none" and body["reasoning_effort"] == "low"
    assert [t["function"]["name"] for t in body["tools"]] == ["search_web"]


def test_replay_keeps_utf8_when_server_sends_no_charset(http):
    # llama.cpp and others send text/event-stream with no charset; requests then assumes ISO-8859-1.
    http.chat.append({"content_type": "text/event-stream", "chunks": sse({"content": "沃斯堡天气…"})})
    out = replay.replay({"id": "t", "model": "m", "messages": [], "tools": []}, http.url)
    assert "".join(d for _, d in out["deltas"]) == "沃斯堡天气…"


def test_replay_raises_on_server_error(http):
    http.chat.append({"status": 500, "chunks": [b"boom"]})
    with pytest.raises(Exception):
        replay.replay({"id": "t", "model": "m", "messages": [], "tools": []}, http.url)


def test_main_reports_failed_turns_and_carries_on(tmp_path, http):
    turns = tmp_path / "turns.jsonl"
    turns.write_text("\n".join(json.dumps({"id": i, "model": "m", "messages": [], "tools": []}) for i in ("a", "b")))
    http.chat.append({"status": 503, "chunks": []})
    http.chat.append({"chunks": sse({"content": "Fine."})})
    done = run_script("replay.py", turns, http.url, scale=1)
    assert done.returncode == 0
    assert "a:" in done.stderr
    rows = [json.loads(l) for l in done.stdout.splitlines()]
    assert [r["id"] for r in rows] == ["b"]


def test_main_with_server_down(tmp_path):
    turns = tmp_path / "turns.jsonl"
    turns.write_text(json.dumps({"id": "x", "model": "m", "messages": [], "tools": []}))
    done = run_script("replay.py", turns, closed_port_url(), scale=1)
    assert done.returncode == 0 and done.stdout == "" and done.stderr.startswith("x:")


def test_report(tmp_path):
    results = tmp_path / "results.jsonl"
    turns = tmp_path / "turns.jsonl"
    results.write_text("\n".join(json.dumps(r) for r in [
        {"id": "a", "t_end": 4.0, "deltas": [[1.0, "One. "], [2.0, "Two. "], [3.0, "Three."]]},
        {"id": "b", "t_end": 2.0, "deltas": [[1.5, "Only one sentence"]]},
        {"id": "c", "t_end": 1.0, "deltas": []},
    ]))
    turns.write_text("\n".join(json.dumps(t) for t in [
        {"id": "a", "narration": ["Let me look. Then more."]},
        {"id": "b", "narration": ["Checking now."]},
    ]))
    done = run_script("replay.py", "--report", results, turns, scale=1)
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0].startswith("3 replayed answers")
    assert len(lines) == 1 + len(replay.RULES)
    one = next(l for l in lines if l.startswith("rule 1 sentence(s) +   0 chars"))
    assert "narration spoken 1/2 (today 2/2)" in one
