import json

import pytest

from fakes import closed_port_url, load, run_script, sse

ns = load("narration_stress")


def test_sentence_ends_skips_blank_lines():
    # The bug the docs record: Flash-Next ends narration with blank lines, once counted as extra sentences.
    assert ns.sentence_ends("I'll check that.\n\n") == [16]
    assert ns.sentence_ends("One. Two.\nThree") == [4, 9]


@pytest.mark.parametrize("name, args, needle", [
    ("search_web", {"query": "vlans"}, "vlans - result 1"),
    ("fetch_url", {"url": "x"}, "Prices start at $199"),
    ("junctionrelay_lab_briefing", {}, "MACHINES (21)"),
    ("junctionrelay_lab_query", {"question": "q"}, "three matching records"),
    ("anything_else", {}, "three matching records"),
])
def test_canned_results(name, args, needle):
    assert needle in ns.canned(name, args)


def test_canned_search_is_json_with_three_results():
    assert len(json.loads(ns.canned("search_web", {}))) == 3


STEP = {"deltas": [(0.1, "I'll "), (0.2, "check "), (0.3, "now.")], "tool_start": 0.5, "secs": 0.6}


def test_released_before_tool_per_unit():
    assert ns.released_before_tool(STEP, "deltas", 1) == "I'll check "
    assert ns.released_before_tool(STEP, "deltas", 3) == ""
    assert ns.released_before_tool(STEP, "deltas", 10) == ""
    assert ns.released_before_tool(STEP, "chars", 4) == "I'll check "
    assert ns.released_before_tool(STEP, "chars", 100) == ""
    assert ns.released_before_tool(STEP, "ms", 250) == "I'll check "  # cutoff 0.25 s
    assert ns.released_before_tool(STEP, "ms", 450) == ""
    assert ns.released_before_tool({"deltas": []}, "chars", 1) == ""


def test_released_before_tool_without_a_tool_uses_step_end():
    step = dict(STEP, tool_start=None)
    assert ns.released_before_tool(step, "ms", 200) == "I'll check now."


def test_first_release():
    assert ns.first_release(STEP, "deltas", 1) == 0.2
    assert ns.first_release(STEP, "deltas", 3) is None
    assert ns.first_release(STEP, "chars", 5) == 0.2  # 5 chars after the first delta, 11 after the second
    assert ns.first_release(STEP, "chars", 100) is None
    assert ns.first_release(STEP, "ms", 100) == pytest.approx(0.2)
    assert ns.first_release(STEP, "ms", 500) is None


def test_stream_step_assembles_tool_calls_and_utf8(http):
    chunks = sse(
        {"content": "沃斯"},
        {"content": "堡。"},
        {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "search_", "arguments": '{"query"'}}]},
        {"tool_calls": [{"index": 0, "function": {"name": "web", "arguments": ': "x"}'}}]},
        {"tool_calls": [{"index": 1, "id": "c2", "function": {"name": "fetch_url", "arguments": "{}"}}]},
    )
    # Split a multi-byte character across two network writes.
    raw = b"".join(chunks)
    cut = raw.index("斯".encode()) + 1
    http.chat.append({"chunks": [raw[:cut], raw[cut:]]})
    content, calls, secs, deltas, tool_start = ns.stream_step(http.url, {"model": "m"})
    assert content == "沃斯堡。"
    assert calls == [{"id": "c1", "name": "search_web", "arguments": '{"query": "x"}'},
                     {"id": "c2", "name": "fetch_url", "arguments": "{}"}]
    assert [d for _, d in deltas] == ["沃斯", "堡。"]
    assert tool_start is not None and tool_start >= deltas[-1][0]


def test_stream_step_raises_on_http_error(http):
    http.chat.append({"status": 500, "chunks": [b"no"]})
    with pytest.raises(Exception):
        ns.stream_step(http.url, {"model": "m"})


def test_run_feeds_canned_results_back_until_an_answer(http):
    http.chat.append({"chunks": sse(
        {"content": "Let me search."},
        {"tool_calls": [{"index": 0, "function": {"name": "search_web", "arguments": "not json"}}]})})
    http.chat.append({"chunks": sse({"content": "The answer."})})
    profile = {"url": http.url, "model": "m", "effort": "high", "system": "sys"}
    out = ns.run("label", profile, "a prompt")
    assert out["model"] == "label" and out["prompt"] == "a prompt"
    assert [s["text"] for s in out["steps"]] == ["Let me search.", "The answer."]
    assert out["steps"][0]["tools"] == ["search_web"] and out["steps"][1]["tools"] == []
    second = http.chat_bodies()[1]
    assert second["reasoning_effort"] == "high"
    assistant, tool = second["messages"][2], second["messages"][3]
    assert assistant["tool_calls"][0]["id"] == "call_0"  # the server gave no id
    assert tool == {"role": "tool", "tool_call_id": "call_0", "content": ns.canned("search_web", {})}


def test_run_stops_at_max_steps(http):
    http.default_chat = {"chunks": sse({"tool_calls": [{"index": 0, "id": "c", "function": {"name": "fetch_url"}}]})}
    out = ns.run("l", {"url": http.url, "model": "m", "system": ""}, "p", max_steps=3)
    assert len(out["steps"]) == 3
    assert "reasoning_effort" not in http.chat_bodies()[0]


def _runs_file(tmp_path):
    narration = {"text": "I'll check.\n\n", "tools": ["search_web"], "secs": 1.0, "tool_start": 0.9,
                 "deltas": [[0.1, "I'll "], [0.2, "check.\n\n"]]}
    long_narration = {"text": "First I look. Then I search. ", "tools": ["fetch_url"], "secs": 1.0, "tool_start": 0.8,
                      "deltas": [[0.1, "First I look. "], [0.2, "Then I search. "]]}
    answer = {"text": "Answer.", "tools": [], "secs": 3.0, "tool_start": None, "deltas": [[1.0, "Ans"], [2.0, "wer."]]}
    path = tmp_path / "runs.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        {"model": "a", "prompt": "p1", "steps": [narration, answer]},
        {"model": "a", "prompt": "p2", "steps": [long_narration, answer]},
        {"model": "b", "prompt": "p1", "steps": [answer]},
    ]))
    return path


def test_report(tmp_path):
    done = run_script("narration_stress.py", "--report", _runs_file(tmp_path), scale=1)
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert out.startswith("3 runs")
    assert "== a: 2 runs, 4 steps, 2 followed by a tool call, 2 of those with text" in out
    assert "rule 1 sentence(s): 2 narration step(s) streamed, in 2 of 2 runs" in out
    assert "rule 2 sentence(s): 1 narration step(s) streamed, in 1 of 2 runs" in out
    assert "rule 3 sentence(s): 0 narration step(s) streamed" in out
    assert "== b: 1 runs, 1 steps, 0 followed by a tool call" in out
    for unit in ns.UNITS:
        assert f"   {unit:6} K=" in out


def test_main_logs_failures_and_keeps_going(tmp_path, http):
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"down": {"url": closed_port_url(), "model": "m", "system": ""},
                                    "up": {"url": http.url, "model": "m", "system": ""}}))
    runs = tmp_path / "runs.jsonl"
    done = run_script("narration_stress.py", profiles, runs, "1", scale=1, timeout=120)
    assert done.returncode == 0
    assert done.stderr.count("down:") == len(ns.PROMPTS)
    rows = [json.loads(l) for l in runs.read_text().splitlines()]
    assert len(rows) == len(ns.PROMPTS) and {r["model"] for r in rows} == {"up"}
