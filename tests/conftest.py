import pytest

from fakes import FakeHTTP, FakeProvider


@pytest.fixture
def http():
    server = FakeHTTP()
    yield server
    server.close()


@pytest.fixture
def provider_factory():
    made = []

    def make(**kwargs):
        made.append(FakeProvider(**kwargs))
        return made[-1]

    yield make
    for p in made:
        p.close()


@pytest.fixture
def prompt_file(tmp_path):
    path = tmp_path / "prompt.txt"
    path.write_text("You are a voice assistant. Hand substantive questions to the chat model.")
    return path
