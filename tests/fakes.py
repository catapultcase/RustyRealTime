"""Stand-ins for the servers the proof scripts talk to: an OpenAI-compatible chat server (SSE), a TTS server, and a
Realtime voice provider over websockets. Nothing here reaches a real model or service."""
import asyncio
import base64
import importlib.util
import io
import json
import subprocess
import sys
import threading
import time
import types
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROOF = ROOT / "proof"
SCALED = ROOT / "tests" / "scaled_run.py"


def load(name):
    """Import a proof script that is safe to import (its run is under `if __name__ == "__main__"`)."""
    spec = importlib.util.spec_from_file_location(f"proof_{name}", PROOF / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wav(seconds=0.3, rate=24000, width=2, channels=1, level=1000):
    """A constant non-zero tone, so every 4800-byte chunk of it reads as voiced to the fake provider."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(level.to_bytes(width, "little", signed=True) * int(rate * seconds) * channels)
    return buf.getvalue()


def sse(*deltas, done=True):
    """One chat completion stream as a list of byte chunks, one SSE event each."""
    chunks = [b"data: " + json.dumps({"choices": [{"delta": d}]}, ensure_ascii=False).encode() + b"\n\n" for d in deltas]
    if done:
        chunks.append(b"data: [DONE]\n\n")
    return chunks


def fast_asyncio(scale=0.05, mapping=None):
    """The asyncio module with sleep scaled down (mapping overrides chosen durations), for a script's own pacing."""
    real = asyncio.sleep

    async def sleep(delay, result=None):
        return await real((mapping or {}).get(delay, delay * scale), result)

    ns = types.SimpleNamespace(**{k: getattr(asyncio, k) for k in dir(asyncio) if not k.startswith("__")})
    ns.sleep = sleep
    return ns


class FakeHTTP:
    """Chat completions (SSE) and TTS on one port. `chat` is a queue of responses; `default_chat` serves the rest."""

    def __init__(self):
        self.requests = []
        self.chat = []
        self.default_chat = {"chunks": sse({"content": "ok"})}
        self.speech = wav()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.requests.append((self.path, body))
                if self.path.endswith("/audio/speech"):
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.end_headers()
                    self.wfile.write(fake.speech)
                    return
                spec = fake.chat.pop(0) if fake.chat else fake.default_chat
                time.sleep(spec.get("delay", 0))
                self.send_response(spec.get("status", 200))
                self.send_header("Content-Type", spec.get("content_type", "text/event-stream"))
                self.end_headers()
                for chunk in spec.get("chunks", []):
                    self.wfile.write(chunk)
                    self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def chat_bodies(self):
        return [b for p, b in self.requests if p.endswith("/chat/completions")]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeProvider:
    """A Realtime voice provider with stream-results support, simple enough to reason about in a test.

    Voice activity: a 4800-byte append with any non-zero byte is speech; the first silent append after speech ends the
    utterance and sends its transcript. Speech that starts after a hand-off is a barge-in: with honor_interrupt, deltas
    that arrive after it are dropped and the final result is not spoken.
    """

    def __init__(self, hand_off=True, hand_off_followups=False, honor_interrupt=True, reject_session=False,
                 error_on_delta=False):
        self.hand_off, self.hand_off_followups = hand_off, hand_off_followups
        self.honor_interrupt, self.reject_session, self.error_on_delta = honor_interrupt, reject_session, error_on_delta
        self.received, self.spoken, self.dropped, self.appends = [], [], [], []
        self.connections = 0
        ready = threading.Event()
        self.loop = asyncio.new_event_loop()

        async def main():
            import websockets

            self.stop = self.loop.create_future()
            async with websockets.serve(self.handler, "127.0.0.1", 0, max_size=None) as server:
                self.url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
                ready.set()
                await self.stop

        self.thread = threading.Thread(target=self.loop.run_until_complete, args=(main(),), daemon=True)
        self.thread.start()
        assert ready.wait(10), "fake provider did not start"

    def close(self):
        self.loop.call_soon_threadsafe(lambda: self.stop.done() or self.stop.set_result(None))
        self.thread.join(10)

    async def handler(self, ws):
        self.connections += 1
        c = {"speaking": False, "utterances": 0, "calls": 0, "call_id": None, "interrupted": False, "answer": None,
             "said": "", "responses": 0}

        async def send(event):
            await ws.send(json.dumps(event))

        async def speak(text, metadata=None):
            c["responses"] += 1
            rid = f"resp_{c['responses']}"
            await send({"type": "response.created", "response": {"id": rid, "metadata": metadata}})
            await send({"type": "response.output_audio.delta", "response_id": rid,
                        "delta": base64.b64encode(b"\1\0" * 240).decode()})
            await send({"type": "response.output_audio_transcript.done", "response_id": rid, "transcript": text})
            await send({"type": "response.done", "response": {"id": rid}})
            self.spoken.append(text)

        async def hand_off():
            c["calls"] += 1
            c["call_id"] = f"call_{c['calls']}"
            c["interrupted"] = False
            c["responses"] += 1
            rid = f"resp_{c['responses']}"
            await send({"type": "response.created", "response": {"id": rid, "metadata": None}})
            await send({"type": "response.output_item.done", "response_id": rid, "item": {
                "type": "function_call", "name": "generate_chat_completion", "call_id": c["call_id"],
                "arguments": json.dumps({"request": "the question"})}})
            await send({"type": "response.done", "response": {"id": rid}})

        await send({"type": "session.created", "session": {}})
        async for raw in ws:
            e = json.loads(raw)
            self.received.append(e)
            kind = e.get("type")
            if kind == "session.update":
                if self.reject_session:
                    await send({"type": "error", "error": {"message": "unknown voice"}})
                else:
                    await send({"type": "session.updated", "session": e["session"], "openwebui_stream_results": True})
            elif kind == "input_audio_buffer.append":
                pcm = base64.b64decode(e["audio"])
                self.appends.append(len(pcm))
                if any(pcm) and not c["speaking"]:
                    c["speaking"] = True
                    if c["call_id"]:
                        c["interrupted"] = True
                elif not any(pcm) and c["speaking"]:
                    c["speaking"] = False
                    c["utterances"] += 1
                    n = c["utterances"]
                    await send({"type": "conversation.item.input_audio_transcription.completed",
                                "item_id": f"item_{n}", "transcript": f"utterance {n}"})
            elif kind == "response.create":
                metadata = (e.get("response") or {}).get("metadata") or {}
                if "input_item_id" in metadata:
                    first = metadata["input_item_id"] == "item_1"
                    if (first and self.hand_off) or (not first and self.hand_off_followups):
                        await hand_off()
                    else:
                        await speak("Okay.")
                elif "call_id" in metadata:
                    answer = c["answer"] or ""
                    if c["interrupted"] and self.honor_interrupt:
                        continue
                    rest = answer[answer.index(c["said"]) + len(c["said"]):] if c["said"] and c["said"] in answer else answer
                    if rest.strip():
                        await speak(rest.strip(), metadata)
            elif kind == "openwebui.function_call_output.delta":
                if self.error_on_delta or e.get("call_id") != c["call_id"]:
                    await send({"type": "error", "error": {"message": "unexpected delta"}})
                elif c["interrupted"] and self.honor_interrupt:
                    self.dropped.append(e["delta"])
                else:
                    c["said"] += e["delta"]
                    await speak(e["delta"], {"openwebui_stream_text": True})
            elif kind == "conversation.item.create":
                item = e.get("item") or {}
                if item.get("type") == "function_call_output":
                    c["answer"] = json.loads(item["output"])["answer"]


def run_script(script, *args, scale=0.05, timeout=60, **kwargs):
    """Run a proof script as its own process with its sleeps scaled down; returns the CompletedProcess."""
    return subprocess.run([sys.executable, str(SCALED), str(scale), str(ROOT / "proof" / script), *map(str, args)],
                          capture_output=True, text=True, timeout=timeout, **kwargs)


def closed_port_url(scheme="http"):
    """A URL nothing listens on, so a connection is refused at once."""
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"{scheme}://127.0.0.1:{port}/v1"
