import io
import zipfile

import pytest
from fastapi.testclient import TestClient

import agent
import web
from store import Store

HEADERS = {"X-Agent": "1"}


@pytest.fixture(autouse=True)
def fresh_data(tmp_path, monkeypatch):
    """Every test gets its own empty database and upload folder."""
    monkeypatch.setattr(web, "store", Store(tmp_path / "data"))
    for state in (web.attempts, web.proposals, web.locks):
        state.clear()


def new_client(name=None):
    client = TestClient(web.app, base_url="http://127.0.0.1")
    if name:
        reply = client.post("/api/signup", headers=HEADERS,
                            data={"name": name, "password": "secret-password"})
        assert reply.status_code == 200
    return client


@pytest.fixture
def client():
    return new_client("asha")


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


def test_entry_file_is_found_automatically(tmp_path):
    (tmp_path / "start.py").write_text('if __name__ == "__main__":\n    pass\n')
    (tmp_path / "other.py").write_text("x = 1\n")
    assert web.find_entry(tmp_path, ["other.py", "start.py"]) == "start.py"
    assert web.find_entry(tmp_path, ["other.py"]) is None
    assert web.find_entry(tmp_path, ["main.py", "start.py"]) == "main.py"


def test_login_is_required():
    anonymous = new_client()
    assert upload(anonymous, {"main.py": ""}).status_code == 401
    assert anonymous.get("/api/me").status_code == 401


def test_users_cannot_reach_each_others_projects(client):
    key = upload(client, {"main.py": "x = 1\n"}).json()["id"]
    other = new_client("ravi")
    assert other.post(f"/api/projects/{key}/check", headers=HEADERS).status_code == 404
    assert other.get(f"/api/projects/{key}/download").status_code == 404
    assert client.get(f"/api/projects/{key}/download").status_code == 200


def test_passwords_are_not_stored_as_text(client):
    assert b"secret-password" not in (web.store.folder / "agent.db").read_bytes()


def test_repeated_wrong_passwords_are_blocked(client):
    guess = {"name": "asha", "password": "wrong-password"}
    codes = [client.post("/api/login", headers=HEADERS, data=guess).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_logout_ends_the_login(client):
    client.post("/api/logout", headers=HEADERS)
    assert client.get("/api/me").status_code == 401


def test_daily_limit_stops_ai_calls(client, monkeypatch):
    monkeypatch.setattr(web, "DAILY_FIX_LIMIT", 0)
    monkeypatch.setattr(agent, "ask_ai", lambda prompt: pytest.fail("AI was called"))
    key = upload(client, {"main.py": "def f()\n    pass\n"}).json()["id"]
    step = client.post(f"/api/projects/{key}/check", headers=HEADERS).json()
    assert "limit" in step["message"]


def test_change_password_logs_out_other_devices(client):
    other = new_client()
    login = {"name": "asha", "password": "secret-password"}
    assert other.post("/api/login", headers=HEADERS, data=login).status_code == 200
    change = {"old": "secret-password", "new": "another-password"}
    assert client.post("/api/password", headers=HEADERS, data=change).status_code == 200
    assert client.get("/api/me").status_code == 200
    assert other.get("/api/me").status_code == 401


def test_delete_account_removes_everything(client):
    upload(client, {"main.py": "x = 1\n"})
    wrong = {"password": "not-the-password"}
    assert client.post("/api/delete-account", headers=HEADERS, data=wrong).status_code == 403
    right = {"password": "secret-password"}
    assert client.post("/api/delete-account", headers=HEADERS, data=right).status_code == 200
    assert web.store.all_projects() == []
    assert list((web.store.folder / "projects").iterdir()) == []


def test_expired_uploads_are_deleted(client, monkeypatch):
    upload(client, {"main.py": "x = 1\n"})
    monkeypatch.setattr(web, "EXPIRY", -1)
    web.remove_expired()
    assert list((web.store.folder / "projects").iterdir()) == []


def test_security_headers(client):
    headers = client.get("/").headers
    assert "script-src 'sha256-" in headers["content-security-policy"]
    assert headers["x-request-id"]


@pytest.mark.parametrize("docker, status", [(True, 200), (False, 503)])
def test_health(client, monkeypatch, docker, status):
    monkeypatch.setattr(web, "docker_running", lambda: docker)
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    assert client.get("/health").status_code == status


def test_total_daily_limit_protects_your_bill(client, monkeypatch):
    monkeypatch.setattr(web, "TOTAL_FIX_LIMIT", 0)
    monkeypatch.setattr(agent, "ask_ai", lambda prompt: pytest.fail("AI was called"))
    key = upload(client, {"main.py": "def f()\n    pass\n"}).json()["id"]
    step = client.post(f"/api/projects/{key}/check", headers=HEADERS).json()
    assert "limit" in step["message"]