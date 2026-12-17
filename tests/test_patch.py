"""The Open WebUI patch: well-formed, its settings agree with each other and the README, and (given a checkout) applies.

  OWUI_SRC=/path/to/open-webui-at-v0.14.0 pytest tests/test_patch.py   # also runs git apply --check
"""
import os
import re
import subprocess

import pytest

from fakes import ROOT

PATCH = ROOT / "poc" / "open-webui-stream-results.patch"
TEXT = PATCH.read_text()
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def files():
    """{path: [added lines]} from the patch."""
    out, current = {}, None
    for line in TEXT.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
            out.setdefault(current, [])
        elif line.startswith("+") and current and not line.startswith("+++"):
            out[current].append(line[1:])
    return out


def test_hunk_headers_match_their_bodies():
    lines = TEXT.splitlines()
    hunks = 0
    i = 0
    while i < len(lines):
        m = HUNK.match(lines[i])
        if not m:
            i += 1
            continue
        hunks += 1
        old = int(m.group(2) or 1)
        new = int(m.group(4) or 1)
        i += 1
        while old > 0 or new > 0:
            assert i < len(lines), f"hunk at {m.group(0)} ends early"
            tag = lines[i][:1]
            if tag == " " or lines[i] == "":
                old, new = old - 1, new - 1
            elif tag == "-":
                old -= 1
            elif tag == "+":
                new -= 1
            elif tag != "\\":
                pytest.fail(f"unexpected line in hunk {m.group(0)}: {lines[i]!r}")
            i += 1
        assert old == 0 and new == 0, f"hunk {m.group(0)} counts do not match its body"
        assert i == len(lines) or lines[i].startswith(("diff --git", "@@", "\\")), \
            f"hunk {m.group(0)} has more lines than its header says"
    assert hunks > 0


def test_touches_call_code_and_settings_only():
    assert set(files()) == {
        "backend/open_webui/config.py",
        "backend/open_webui/routers/audio/__init__.py",
        "backend/open_webui/routers/audio/realtime.py",
        "src/lib/apis/audio/index.ts",
        "src/lib/components/admin/Settings/Audio.svelte",
        "src/lib/i18n/locales/en-US/translation.json",
        "src/lib/utils/realtime.test.ts",
        "src/lib/utils/realtime.ts",
    }


def test_settings_defaults_agree():
    f = files()
    added = {path: "\n".join(lines) for path, lines in f.items()}
    assert "os.getenv('AUDIO_REALTIME_STREAM_RESULTS', 'False')" in added["backend/open_webui/config.py"]
    assert "os.getenv('AUDIO_REALTIME_STREAM_LOOKAHEAD_BYTES', '400')" in added["backend/open_webui/config.py"]
    form = added["backend/open_webui/routers/audio/__init__.py"]
    assert "STREAM_RESULTS: bool = False" in form
    assert "STREAM_LOOKAHEAD_BYTES: int = Field(default=400, ge=0, le=10000)" in form
    assert "config.get('audio.realtime.stream_lookahead_bytes', 400)" in added["backend/open_webui/routers/audio/realtime.py"]
    svelte = added["src/lib/components/admin/Settings/Audio.svelte"]
    assert "STREAM_RESULTS: false," in svelte and "STREAM_LOOKAHEAD_BYTES: 400," in svelte
    assert 'min="0"' in svelte and 'max="10000"' in svelte  # the form's bounds


def test_settings_keys_are_wired_end_to_end():
    added = "\n".join(l for lines in files().values() for l in lines)
    for key in ("audio.realtime.stream_results", "audio.realtime.stream_lookahead_bytes"):
        # Default config, the router's key map, the call's list of keys to load, and its read.
        assert added.count(f"'{key}'") == 4, key


def test_new_i18n_strings_are_used_by_the_settings_page():
    svelte = "\n".join(files()["src/lib/components/admin/Settings/Audio.svelte"])
    keys = re.findall(r'^\t"(.+)": ""', "\n".join(files()["src/lib/i18n/locales/en-US/translation.json"]), re.M)
    keys = [k for k in keys if f'-\t"{k}"' not in TEXT]  # a context key re-added with a comma
    assert len(keys) == 4 and all(k in svelte for k in keys)


def test_readme_names_the_patch_settings():
    readme = (ROOT / "README.md").read_text()
    for env in ("AUDIO_REALTIME_STREAM_RESULTS", "AUDIO_REALTIME_STREAM_LOOKAHEAD_BYTES"):
        assert env in readme and env in TEXT
    assert "openwebui_stream_results" in readme and "event.get('openwebui_stream_results') is True" in TEXT


@pytest.mark.skipif(not os.environ.get("OWUI_SRC"), reason="set OWUI_SRC to an Open WebUI v0.14.0 checkout")
def test_applies_to_open_webui():
    done = subprocess.run(["git", "apply", "--check", str(PATCH)], cwd=os.environ["OWUI_SRC"],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
