"""The call-playing scripts (interrupt_test, followup_test, bridge_stream_test) against a fake voice provider."""
import asyncio
import json

import pytest

from fakes import closed_port_url, fast_asyncio, load, run_script, wav

interrupt = load("interrupt_test")
followup = load("followup_test")

TONE = b"\xe8\x03" * 7200  # 0.3 s of non-zero 16-bit PCM at 24 kHz: 3 appends of 4800 bytes
SILENCE = b"\0" * 96000


def said_like_harness(provider):
    return [e for e in provider.received if e["type"] == "openwebui.function_call_output.delta"]


# --- interrupt_test: talking over a streamed answer ---------------------------------------------------------------


def run_interrupt(monkeypatch, provider, prompt_file):
    # The streamer's 0.7 s gap stays wide against the 0.6 s wait before the user talks: the order is the test.
    monkeypatch.setattr(interrupt, "asyncio", fast_asyncio(0.02, {0.7: 0.25, 0.6: 0.05}))
    audio = {"question": TONE + SILENCE, "speech": TONE + SILENCE, "noise": TONE + SILENCE}
    return asyncio.run(interrupt.trial(provider.url, "voice", str(prompt_file), "speech", audio))


def test_interrupt_stops_the_rest_of_a_streamed_answer(monkeypatch, provider_factory, prompt_file):
    provider = provider_factory(honor_interrupt=True)
    row = run_interrupt(monkeypatch, provider, prompt_file)
    assert row["first_handoff"] is True
    assert row["heard"] == ["utterance 2"]
    assert row["answer_sentences_after"] == 0
    assert row["said_after"] == ["Okay."]  # the voice model answers the interruption instead
    assert provider.dropped == interrupt.SENTENCES[1:]
    deltas = said_like_harness(provider)
    assert [d["delta"] for d in deltas] == interrupt.SENTENCES and {d["call_id"] for d in deltas} == {"call_1"}


def test_interrupt_harness_catches_a_provider_that_keeps_talking(monkeypatch, provider_factory, prompt_file):
    provider = provider_factory(honor_interrupt=False)
    row = run_interrupt(monkeypatch, provider, prompt_file)
    assert row["answer_sentences_after"] == len(interrupt.SENTENCES) - 1


def test_interrupt_without_a_hand_off(monkeypatch, provider_factory, prompt_file):
    provider = provider_factory(hand_off=False)
    row = run_interrupt(monkeypatch, provider, prompt_file)
    assert row == {"kind": "speech", "first_handoff": False}
    assert said_like_harness(provider) == []


def test_interrupt_session_setup(monkeypatch, provider_factory, prompt_file):
    provider = provider_factory()
    run_interrupt(monkeypatch, provider, prompt_file)
    session = next(e for e in provider.received if e["type"] == "session.update")["session"]
    assert session["instructions"] == prompt_file.read_text()
    assert session["tools"][0]["name"] == "generate_chat_completion" and session["tool_choice"] == "auto"
    detection = session["audio"]["input"]["turn_detection"]
    assert detection["interrupt_response"] is True and detection["create_response"] is False
    assert session["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert set(provider.appends) == {4800}  # 100 ms of 24 kHz 16-bit mono per append


def test_interrupt_main_records_errors_after_retries(monkeypatch, http, prompt_file, capsys):
    monkeypatch.setattr(interrupt, "asyncio", fast_asyncio(0.001))
    asyncio.run(interrupt.main(closed_port_url("ws"), http.url, "voice", str(prompt_file), 1))
    rows = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert [r["kind"] for r in rows] == ["speech", "noise"] and all("error" in r for r in rows)
    speech_requests = [b for p, b in http.requests if p.endswith("/audio/speech")]
    assert [b["input"] for b in speech_requests] == [interrupt.QUESTION, interrupt.STOP]
    assert all(b["response_format"] == "wav" and b["voice"] == "voice" for b in speech_requests)


def test_noise_is_bounded_pcm():
    import random

    random.seed(1)
    pcm = interrupt.noise(seconds=0.5, level=100)
    assert len(pcm) == 24000
    samples = [int.from_bytes(pcm[i:i + 2], "little", signed=True) for i in range(0, len(pcm), 2)]
    assert max(samples) <= 100 and min(samples) >= -100 and any(samples)


def test_interrupt_report(tmp_path):
    rows = [{"kind": "speech", "first_handoff": True, "answer_sentences_after": 0, "said_after": ["Okay."]},
            {"kind": "speech", "first_handoff": True, "answer_sentences_after": 2, "said_after": ["It made", "x"]},
            {"kind": "noise", "first_handoff": True, "answer_sentences_after": 0, "said_after": []},
            {"kind": "noise", "error": "boom"},
            {"kind": "speech", "first_handoff": False}]
    path = tmp_path / "interrupts.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))
    out = run_script("interrupt_test.py", "--report", path, scale=1).stdout
    assert "speech: answer stopped after the interruption 1/2 (errors 0)" in out
    assert "still spoke: ['It made', 'x']" in out
    assert "noise: answer stopped after the interruption 1/1 (errors 1)" in out


# --- followup_test: does streaming change whether a follow-up is handed off ---------------------------------------


def run_followup(monkeypatch, provider, prompt_file, condition):
    monkeypatch.setattr(followup, "asyncio", fast_asyncio(0.02))
    monkeypatch.setattr(followup, "BRIDGE", provider.url, raising=False)
    monkeypatch.setattr(followup, "VOICE", "voice", raising=False)
    monkeypatch.setattr(followup, "PROMPT", str(prompt_file), raising=False)
    text = followup.FOLLOWUPS[0]
    return asyncio.run(followup.trial(condition, text, {followup.QUESTION: TONE + SILENCE, text: TONE + SILENCE}))


@pytest.mark.parametrize("condition", ["A", "B"])
@pytest.mark.parametrize("hands_off", [True, False])
def test_followup_records_whether_the_follow_up_was_handed_off(monkeypatch, provider_factory, prompt_file,
                                                               condition, hands_off):
    provider = provider_factory(hand_off_followups=hands_off)
    row = run_followup(monkeypatch, provider, prompt_file, condition)
    assert row["first_handoff"] is True and row["handed_off"] is hands_off
    assert row["heard"] == ["utterance 2"]


def test_followup_streamed_condition_sends_the_whole_answer_as_deltas(monkeypatch, provider_factory, prompt_file):
    provider = provider_factory(hand_off_followups=True)
    run_followup(monkeypatch, provider, prompt_file, "B")
    kinds = [e["type"] for e in provider.received if e["type"] != "input_audio_buffer.append"]
    deltas = said_like_harness(provider)
    assert "".join(d["delta"] for d in deltas) == followup.ANSWER
    result = next(e for e in provider.received if e["type"] == "conversation.item.create")
    assert json.loads(result["item"]["output"]) == {"status": "completed", "answer": followup.ANSWER}
    # B speaks the result only after the follow-up: the last request is the result's response.create.
    last = [e for e in provider.received if e["type"] == "response.create"][-1]
    assert last["response"]["metadata"] == {"call_id": "call_1"} and last["response"]["tool_choice"] == "none"
    assert kinds.index("conversation.item.create") < len(kinds) - 1


def test_followup_without_a_first_hand_off(monkeypatch, provider_factory, prompt_file):
    provider = provider_factory(hand_off=False)
    row = run_followup(monkeypatch, provider, prompt_file, "A")
    assert row == {"condition": "A", "followup": followup.FOLLOWUPS[0], "first_handoff": False}


def test_followup_main_records_errors_after_retries(monkeypatch, http, prompt_file, capsys):
    monkeypatch.setattr(followup, "asyncio", fast_asyncio(0.001))
    for name, value in {"BRIDGE": closed_port_url("ws"), "TTS": http.url, "VOICE": "v", "PROMPT": str(prompt_file),
                        "REPS": 1}.items():
        monkeypatch.setattr(followup, name, value, raising=False)
    asyncio.run(followup.main())
    rows = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert len(rows) == 2 * len(followup.FOLLOWUPS) and all("error" in r for r in rows)


def test_followup_report(tmp_path):
    rows = [{"condition": "A", "first_handoff": True, "handed_off": True},
            {"condition": "A", "first_handoff": True, "handed_off": False},
            {"condition": "B", "first_handoff": True, "handed_off": True},
            {"condition": "B", "first_handoff": False},
            {"condition": "B", "error": "boom"}]
    path = tmp_path / "followups.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))
    out = run_script("followup_test.py", "--report", path, scale=1).stdout
    assert "A: follow-up handed off 1/2 (first question not handed off: 0, errors: 0)" in out
    assert "B: follow-up handed off 1/1 (first question not handed off: 1, errors: 1)" in out


# --- bridge_stream_test: end to end over one call ---------------------------------------------------------------


def bridge_run(provider, http, prompt_file):
    return run_script("bridge_stream_test.py", provider.url, http.url, "voice", prompt_file, scale=0.05)


def test_bridge_stream_pass(provider_factory, http, prompt_file):
    provider = provider_factory()
    done = bridge_run(provider, http, prompt_file)
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert "errors: none" in out
    assert "hand-off" in out and "final result" in out and "respond" in out
    deltas = [d["delta"] for d in said_like_harness(provider)]
    assert len(deltas) == 2 and deltas[1].startswith(" Jamie Lee Curtis")
    # Every streamed sentence was spoken, each in its own response marked as streamed text.
    assert provider.spoken == deltas  # and the final result added nothing already said
    assert out.count("'openwebui_stream_text': True") == 2
    final = json.loads(next(e for e in provider.received if e["type"] == "conversation.item.create")["item"]["output"])
    assert final["status"] == "completed" and final["answer"].startswith("Let me look that up.\n")
    assert all(n == 4800 for n in provider.appends[:-1]) and 0 < provider.appends[-1] <= 4800


def test_bridge_stream_reports_provider_errors(provider_factory, http, prompt_file):
    done = bridge_run(provider_factory(error_on_delta=True), http, prompt_file)
    assert done.returncode == 0, done.stderr
    assert "errors: none" not in done.stdout and "unexpected delta" in done.stdout


def test_bridge_stream_fails_without_a_hand_off(provider_factory, http, prompt_file):
    done = bridge_run(provider_factory(hand_off=False), http, prompt_file)
    assert done.returncode == 1
    assert "FAIL: the voice model did not hand the question off" in done.stderr


def test_bridge_stream_fails_when_the_provider_rejects_the_session(provider_factory, http, prompt_file):
    done = bridge_run(provider_factory(reject_session=True), http, prompt_file)
    assert done.returncode != 0 and "AssertionError" in done.stderr


def test_bridge_stream_rejects_tts_audio_in_the_wrong_format(provider_factory, http, prompt_file):
    http.speech = wav(rate=16000)
    done = bridge_run(provider_factory(), http, prompt_file)
    assert done.returncode != 0 and "AssertionError" in done.stderr


def test_bridge_stream_with_tts_down(provider_factory, prompt_file):
    done = run_script("bridge_stream_test.py", provider_factory().url, closed_port_url(), "voice", prompt_file)
    assert done.returncode != 0 and "URLError" in done.stderr
