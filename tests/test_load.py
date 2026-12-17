import threading

from fakes import closed_port_url, run_script, sse

SCALE = 1 / 60  # load.py reports once a minute: once a second here


def run_load(tmp_path, url, *extra, stop_after=2.5):
    stop = tmp_path / "stop"
    threading.Timer(stop_after, stop.touch).start()
    return run_script("load.py", url, "m", 2, stop, *extra, scale=SCALE, timeout=30)


def test_load_streams_until_the_stop_file(tmp_path, http):
    http.default_chat = {"chunks": sse({"content": "a"}, {"content": "b"}), "delay": 0.05}
    done = run_load(tmp_path, http.url, "low")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines and all(l.startswith("m: ") and l.endswith("deltas/s across 2 load streams") for l in lines)
    bodies = http.chat_bodies()
    assert len(bodies) >= 2
    assert all(b["stream"] is True and b["model"] == "m" and b["reasoning_effort"] == "low" for b in bodies)


def test_load_without_effort(tmp_path, http):
    http.default_chat = {"chunks": sse({"content": "a"}), "delay": 0.05}
    run_load(tmp_path, http.url, stop_after=1.5)
    assert http.chat_bodies() and all("reasoning_effort" not in b for b in http.chat_bodies())


def test_load_keeps_trying_when_the_server_is_down(tmp_path):
    done = run_load(tmp_path, closed_port_url(), stop_after=1.5)
    assert done.returncode == 0
    assert "load stream:" in done.stdout


def test_load_stops_at_once_when_the_stop_file_exists(tmp_path, http):
    (tmp_path / "stop").touch()
    done = run_script("load.py", http.url, "m", 2, tmp_path / "stop", scale=SCALE, timeout=30)
    assert done.returncode == 0 and done.stdout == "" and http.chat_bodies() == []
