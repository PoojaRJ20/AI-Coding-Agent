import io
import zipfile

import pytest
from fastapi.testclient import TestClient

import agent
import web

HEADERS = {"X-Agent": "1"}


@pytest.fixture
def client():
    return TestClient(web.app, base_url="http://127.0.0.1")


def make_zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def upload(client, files, **form):
    return client.post("/api/projects", headers=HEADERS, data=form,
                       files={"file": ("p.zip", make_zip(files))})


FIX = ("FILE: main.py\n<<<<<<< SEARCH\ndef f()\n=======\ndef f():\n>>>>>>> REPLACE")


def test_approve_then_download(client, monkeypatch):
    monkeypatch.setattr(agent, "ask_ai", lambda prompt: FIX)
    key = upload(client, {"shop/main.py": "def f()\n    pass\n", "shop/notes.txt": "hi"}).json()["id"]
    step = client.post(f"/api/projects/{key}/check", headers=HEADERS).json()
    assert step["status"] == "proposal" and step["diffs"][0]["file"] == "main.py"
    form = {"proposal_id": step["proposal_id"], "approve": "true"}
    assert client.post(f"/api/projects/{key}/decision", headers=HEADERS, data=form).status_code == 200
    assert client.post(f"/api/projects/{key}/check", headers=HEADERS).json()["status"] == "done"
    result = zipfile.ZipFile(io.BytesIO(client.get(f"/api/projects/{key}/download").content))
    assert sorted(result.namelist()) == ["main.py", "notes.txt"]  # no backup files
    assert result.read("main.py") == b"def f():\n    pass\n"


def test_reject_leaves_code_unchanged(client, monkeypatch):
    monkeypatch.setattr(agent, "ask_ai", lambda prompt: FIX)
    key = upload(client, {"main.py": "def f()\n    pass\n"}).json()["id"]
    step = client.post(f"/api/projects/{key}/check", headers=HEADERS).json()
    form = {"proposal_id": step["proposal_id"], "approve": "false"}
    client.post(f"/api/projects/{key}/decision", headers=HEADERS, data=form)
    result = zipfile.ZipFile(io.BytesIO(client.get(f"/api/projects/{key}/download").content))
    assert result.read("main.py") == b"def f()\n    pass\n"
    assert client.post(f"/api/projects/{key}/decision", headers=HEADERS, data=form).status_code == 409


def test_crash_is_turned_into_a_proposal(client, monkeypatch):
    monkeypatch.setattr(agent, "ensure_image", lambda: True)
    trace = 'Traceback:\n  File "/app/main.py", line 1, in <module>\nZeroDivisionError: x'
    monkeypatch.setattr(agent, "run_in_docker", lambda *a: (1, "", trace, 0.5))
    monkeypatch.setattr(agent, "ask_ai", lambda prompt:
                        "FILE: main.py\n<<<<<<< SEARCH\nprint(1/0)\n=======\nprint(1)\n>>>>>>> REPLACE")
    key = upload(client, {"main.py": "print(1/0)\n"}, entry="main.py", run="true").json()["id"]
    step = client.post(f"/api/projects/{key}/check", headers=HEADERS).json()
    assert step["status"] == "proposal" and step["seconds"] == 0.5


@pytest.mark.parametrize("name", ["../evil.py", "/evil.py", "a/../../evil.py", "C:/evil.py"])
def test_unsafe_zip_paths_are_refused(client, name):
    assert upload(client, {name: "x = 1\n"}).status_code == 400


def test_zip_bomb_is_refused(client, monkeypatch):
    monkeypatch.setattr(web, "MAX_UNPACKED", 1000)
    assert upload(client, {"main.py": "#" * 5000}).status_code == 400


def test_forged_requests_are_refused(client):
    reply = client.post("/api/projects", files={"file": ("p.zip", make_zip({"a.py": ""}))})
    assert reply.status_code == 403