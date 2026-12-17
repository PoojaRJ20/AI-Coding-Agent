"""Web app: upload a zipped Python project, approve fixes, download the result.

Run:  python -m uvicorn web:app
Then open http://127.0.0.1:8000

Settings (environment variables):
  AGENT_DATA        folder for the database and uploads (default: data)
  DAILY_FIX_LIMIT   AI suggestions per user per day (default: 30)
  ALLOW_SIGNUP      set to 0 to stop new accounts
  COOKIE_SECURE     set to 1 when the site is served over HTTPS
  TOTAL_FIX_LIMIT   AI suggestions per day for all users together (default: 200)
"""
import base64
import difflib
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path, PurePosixPath

from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

import agent
from store import LOGIN_LIFETIME, Store

MAX_UPLOAD = 10 * 1024 * 1024  # zip size
MAX_UNPACKED = 50 * 1024 * 1024
MAX_FILES = 1000
MAX_FIXES = 20  # AI suggestions per project, to control cost
MAX_PROJECTS = 100
PROJECTS_PER_USER = 3  # older uploads are deleted
EXPIRY = 3600  # seconds of inactivity before an upload is deleted
DAILY_FIX_LIMIT = int(os.environ.get("DAILY_FIX_LIMIT", "30"))
ALLOW_SIGNUP = os.environ.get("ALLOW_SIGNUP", "1") == "1"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"
TOTAL_FIX_LIMIT = int(os.environ.get("TOTAL_FIX_LIMIT", "200"))  # caps your AI cost
CLEANUP_EVERY = 600  # seconds

def content_policy() -> str:
    """Let the browser run only the page's own script and style."""
    page = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    hashes = {}
    for tag in ("script", "style"):
        parts = re.findall(rf"<{tag}>(.*?)</{tag}>", page, re.DOTALL)
        hashes[tag] = " ".join(
            "'sha256-" + base64.b64encode(hashlib.sha256(p.encode()).digest()).decode() + "'"
            for p in parts)
    return ("default-src 'none'; connect-src 'self'; img-src 'self'; "
            f"script-src {hashes['script']}; "
            f"style-src {hashes['style']} https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'")


CONTENT_POLICY = content_policy()
log = logging.getLogger("agent_web")


def setup_logging(folder: Path):
    """Write to the screen and to a file that cannot grow without limit."""
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    for handler in (logging.StreamHandler(),
                    RotatingFileHandler(folder / "agent.log", maxBytes=1_000_000,
                                        backupCount=3, encoding="utf-8")):
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)


def cleanup_loop(stop: threading.Event):
    while True:
        try:
            with state_lock:
                remove_expired()
        except Exception:
            log.exception("Cleanup failed")
        if stop.wait(CLEANUP_EVERY):
            return


@asynccontextmanager
async def lifespan(app):
    setup_logging(store.folder)
    stop = threading.Event()
    threading.Thread(target=cleanup_loop, args=(stop,), daemon=True).start()
    log.info("Server started")
    yield
    stop.set()
    log.info("Server stopped")


# The automatic API pages are off: they are not meant for users.
app = FastAPI(title="AI Coding Agent", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

store = Store(Path(os.environ.get("AGENT_DATA", "data")))
locks = {}  # one per project, so two requests cannot edit it together
proposals = {}  # changes waiting for approval: (id, {path: new text}, response)
attempts = {}  # recent failed logins and new accounts
state_lock = threading.Lock()
docker_slots = threading.BoundedSemaphore(2)  # containers running at once


class Project:
    def __init__(self, row, user_id: int):
        self.key, self.user_id = row["key"], user_id
        self.temp = store.folder / "projects" / row["folder"]
        self.root = self.temp / row["root"]
        self.entry, self.run, self.fixes = row["entry"], bool(row["run"]), row["fixes"]
        self.backups = set(json.loads(row["backups"]))  # left out of the download


def lock_for(key: str):
    with state_lock:
        return locks.setdefault(key, threading.Lock())


@app.middleware("http")
async def protect(request: Request, call_next):
    request.state.request_id = secrets.token_hex(4)
    start = time.perf_counter()
    length = request.headers.get("content-length", "0")
    # Other websites cannot send this header to us, which blocks forged requests.
    if request.method in ("POST", "DELETE") and request.headers.get("x-agent") != "1":
        response = JSONResponse({"detail": "Forbidden"}, status_code=403)
    elif length.isdigit() and int(length) > MAX_UPLOAD + 100_000:
        response = JSONResponse({"detail": "The upload is too large."}, status_code=413)
    else:
        response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = CONTENT_POLICY
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    path = re.sub(r"(/api/projects/)[^/]+", r"\1<id>", request.url.path)
    log.info("%s %s %s %d %.0fms", request.state.request_id, request.method, path,
             response.status_code, (time.perf_counter() - start) * 1000)
    return response


def safe_extract(data: bytes, destination: Path):
    """Unpack a zip, refusing anything that could escape or fill the disk."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            items = [i for i in archive.infolist() if not i.filename.startswith("__MACOSX/")]
            if len(items) > MAX_FILES:
                raise ValueError(f"The zip has more than {MAX_FILES} files.")
            total = 0
            for item in items:
                name = PurePosixPath(item.filename)
                if (name.is_absolute() or ".." in name.parts
                        or "\\" in item.filename or ":" in item.filename):
                    raise ValueError("The zip contains an unsafe file path.")
                if (item.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError("The zip contains a link, which is not allowed.")
                if item.flag_bits & 1:
                    raise ValueError("Password-protected zips are not supported.")
                target = destination.joinpath(*name.parts)
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, open(target, "wb") as out:
                    while chunk := source.read(65536):
                        total += len(chunk)  # count real bytes, not the zip's claim
                        if total > MAX_UNPACKED:
                            raise ValueError("The unpacked project is too large.")
                        out.write(chunk)
    except (zipfile.BadZipFile, NotImplementedError, OSError, RuntimeError):
        raise ValueError("This zip file could not be read.")

    # The container runs as an unprivileged user, so it needs read access.
    for folder, _, files in os.walk(destination):
        os.chmod(folder, 0o755)
        for file in files:
            os.chmod(os.path.join(folder, file), 0o644)


def delete_project(row):
    shutil.rmtree(store.folder / "projects" / row["folder"], ignore_errors=True)
    store.remove_project(row["key"])
    proposals.pop(row["key"], None)
    locks.pop(row["key"], None)


def is_busy(key: str) -> bool:
    return key in locks and locks[key].locked()


def remove_expired():
    for row in store.all_projects():
        if time.time() - row["used"] > EXPIRY and not is_busy(row["key"]):
            delete_project(row)


def clean_up(user_id: int):
    """Delete expired uploads, and this user's oldest ones beyond the limit."""
    rows = store.all_projects()  # oldest first
    mine = [row for row in rows if row["user_id"] == user_id]
    surplus = {row["key"] for row in mine[:max(0, len(mine) - PROJECTS_PER_USER + 1)]}
    for row in rows:
        expired = time.time() - row["used"] > EXPIRY
        if (expired or row["key"] in surplus) and not is_busy(row["key"]):
            delete_project(row)


def current_user(request: Request):
    user = store.user_for(request.cookies.get("login", ""))
    if not user:
        raise HTTPException(401, "Please log in.")
    return user


def get_project(key: str, user=Depends(current_user)) -> Project:
    """Only the owner can reach a project; others are told it does not exist."""
    row = store.project(key, user["id"])
    if not row:
        raise HTTPException(404, "Project not found. Please upload it again.")
    return Project(row, user["id"])


def find_entry(root: Path, files):
    """Guess which file starts the program, or None if it is unclear."""
    for name in ("main.py", "app.py", "run.py"):
        if name in files:
            return name
    marker = re.compile(rb"^if __name__ == .__main__.:", re.MULTILINE)
    starts = [name for name in files if marker.search((root / name).read_bytes())]
    return starts[0] if len(starts) == 1 else None


def limit_attempts(key: str, maximum: int = 5, window: int = 900, record=True):
    with state_lock:
        recent = [t for t in attempts.get(key, []) if time.time() - t < window]
        if len(recent) >= maximum:
            raise HTTPException(429, "Too many attempts. Please try again in 15 minutes.")
        attempts[key] = recent + [time.time()] if record else recent


def log_in(response: Response, user_id: int):
    response.set_cookie("login", store.create_login(user_id), max_age=LOGIN_LIFETIME,
                        httponly=True, samesite="strict", secure=COOKIE_SECURE)


@app.post("/api/signup")
def signup(request: Request, response: Response,
           name: str = Form(...), password: str = Form(...)):
    if not ALLOW_SIGNUP:
        raise HTTPException(403, "New accounts are closed.")
    name = name.strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,30}", name):
        raise HTTPException(400, "Username: 3 to 30 letters, numbers or underscores.")
    if not 8 <= len(password) <= 200:
        raise HTTPException(400, "Password: at least 8 characters.")
    limit_attempts(f"signup:{request.client.host}")
    user_id = store.create_user(name, password)
    if not user_id:
        raise HTTPException(409, "That username is taken.")
    log_in(response, user_id)
    log.info("New account: %s", name)
    return {"name": name}


@app.post("/api/login")
def login(request: Request, response: Response,
          name: str = Form(...), password: str = Form(...)):
    name = name.strip().lower()[:30]
    key = f"login:{request.client.host}:{name}"
    limit_attempts(key, record=False)
    user_id = store.check_password(name, password[:200])
    if not user_id:
        limit_attempts(key)
        raise HTTPException(401, "Wrong username or password.")
    log_in(response, user_id)
    return {"name": name}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    store.logout(request.cookies.get("login", ""))
    response.delete_cookie("login")
    return {"ok": True}


@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"name": user["name"]}


@app.post("/api/password")
def change_password(response: Response, old: str = Form(...), new: str = Form(...),
                    user=Depends(current_user)):
    key = f"password:{user['id']}"
    limit_attempts(key, record=False)
    if not store.check_password(user["name"], old[:200]):
        limit_attempts(key)
        raise HTTPException(403, "The current password is wrong.")
    if not 8 <= len(new) <= 200:
        raise HTTPException(400, "Password: at least 8 characters.")
    store.set_password(user["id"], new)  # also logs out every other device
    log_in(response, user["id"])
    log.info("Password changed: user %d", user["id"])
    return {"ok": True}


@app.post("/api/delete-account")
def delete_account(response: Response, password: str = Form(...), user=Depends(current_user)):
    key = f"password:{user['id']}"
    limit_attempts(key, record=False)
    if not store.check_password(user["name"], password[:200]):
        limit_attempts(key)
        raise HTTPException(403, "The password is wrong.")
    with state_lock:
        rows = [r for r in store.all_projects() if r["user_id"] == user["id"]]
        if any(is_busy(r["key"]) for r in rows):
            raise HTTPException(409, "A check is still running. Try again shortly.")
        for row in rows:
            delete_project(row)
        store.delete_user(user["id"])
    response.delete_cookie("login")
    log.info("Account deleted: user %d", user["id"])
    return {"deleted": True}


docker_status = {"checked": 0.0, "ok": False}


def docker_running() -> bool:
    """Ask Docker at most every 30 seconds, so this cannot be used to flood it."""
    if time.time() - docker_status["checked"] > 30:
        try:
            ok = subprocess.run(["docker", "info"], capture_output=True, timeout=5).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        docker_status.update(checked=time.time(), ok=ok)
    return docker_status["ok"]


@app.get("/health")
def health():
    """For monitoring: 200 when the app can do its job, 503 when it cannot."""
    try:
        with store.db() as db:
            db.execute("SELECT 1 FROM users LIMIT 1")
        database = True
    except Exception:
        log.exception("Database check failed")
        database = False
    checks = {"database": database, "docker": docker_running(),
              "ai_key": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GROQ_API_KEY"))}
    return JSONResponse(checks, status_code=200 if all(checks.values()) else 503)


@app.get("/")
def home():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.post("/api/projects")
def upload(file: UploadFile, entry: str = Form(""), run: bool = Form(False),
           user=Depends(current_user)):
    data = file.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "The upload is too large.")

    temp = Path(tempfile.mkdtemp(dir=store.folder / "projects")).resolve()
    try:
        source = temp / "project"
        source.mkdir()
        safe_extract(data, source)
        entries = list(source.iterdir())
        # A zipped folder usually holds one folder: work inside it.
        root = entries[0] if len(entries) == 1 and entries[0].is_dir() else source
        files = [p.relative_to(root).as_posix() for p in agent.find_python_files(root)]
        if not files:
            raise ValueError("No Python files were found in the zip.")
        entry = entry.strip().replace("\\", "/")
        if entry and entry not in files:
            raise ValueError(f"{entry} was not found. Python files: {', '.join(files[:20])}")
        if run and not entry:
            entry = find_entry(root, files)
            if not entry:
                raise ValueError("Which file starts your program? Enter one of: "
                                 + ", ".join(files[:20]))
        with state_lock:
            clean_up(user["id"])
            if len(store.all_projects()) >= MAX_PROJECTS:
                raise HTTPException(503, "The server is busy. Please try again later.")
            key = secrets.token_urlsafe(24)
            store.add_project(key, user["id"], temp.name,
                              root.relative_to(temp).as_posix(), entry, run)
        log.info("Upload by %s: %d Python files", user["name"], len(files))
    except ValueError as error:
        shutil.rmtree(temp, ignore_errors=True)
        raise HTTPException(400, str(error))
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    return {"id": key, "files": files}


def make_proposal(project: Project, locations, error: str, **extra):
    if project.fixes >= MAX_FIXES:
        return {"status": "stuck", "message": "The fix limit for this project was reached.",
                "error": error, **extra}
    if not store.take_fix(project.user_id, DAILY_FIX_LIMIT):
        return {"status": "stuck", "message": "You reached today's fix limit. Come back tomorrow.",
                "error": error, **extra}
    if not store.take_fix(0, TOTAL_FIX_LIMIT):  # user 0 counts everyone together
        return {"status": "stuck", "message": "The service is at today's limit. Try tomorrow.",
                "error": error, **extra}
    try:
        changes = agent.propose(project.root, locations, error)
    except agent.AIError as problem:
        raise HTTPException(503, str(problem))
    except UnicodeDecodeError:
        return {"status": "stuck", "message": "A file is not UTF-8 text.", "error": error, **extra}
    project.fixes += 1
    if not changes:
        return {"status": "stuck", "message": "No usable fix was suggested.",
                "error": error, **extra}
    diffs = []
    for path, new in changes.items():
        name = path.relative_to(project.root).as_posix()
        diff = difflib.unified_diff(agent.load(path).splitlines(), new.splitlines(),
                                    "before", "after", lineterm="")
        diffs.append({"file": name, "diff": list(diff)})
    proposal_id = secrets.token_hex(8)
    response = {"status": "proposal", "proposal_id": proposal_id, "error": error,
                "diffs": diffs, **extra}
    proposals[project.key] = (proposal_id, changes, response)
    store.save_progress(project.key, project.fixes, project.backups)
    return response


def next_step(project: Project):
    if project.key in proposals:
        return proposals[project.key][2]

    for path in agent.find_python_files(project.root):
        error = agent.find_error(path)
        if error:
            name = path.relative_to(project.root).as_posix()
            return make_proposal(project, agent.error_locations(path, error),
                                 f"{name}: {error}")

    if not project.run:
        return {"status": "done",
                "message": "No syntax errors or undefined names. The code was not run."}

    with docker_slots:
        if not agent.ensure_image():
            return {"status": "stuck", "message": "Docker is not available on the server."}
        code, output, errors, seconds = agent.run_in_docker(project.root, project.entry)
    run = {"output": output[-3000:], "seconds": round(seconds, 2)}
    if code == 0:
        return {"status": "done", "message": f"{project.entry} ran without errors.", **run}
    errors = errors[-3000:]
    places = agent.failing_places(project.root, errors)
    reason = agent.unfixable_reason(code, errors)
    if reason or not places:
        return {"status": "stuck", "message": reason or "This could not be fixed automatically.",
                "error": errors, **run}
    return make_proposal(project, places, errors, **run)


@app.post("/api/projects/{key}/check")
def check(project: Project = Depends(get_project)):
    with lock_for(project.key):
        return next_step(project)


@app.post("/api/projects/{key}/decision")
def decide(proposal_id: str = Form(...), approve: bool = Form(...),
           project: Project = Depends(get_project)):
    with lock_for(project.key):
        proposal = proposals.get(project.key)
        if not proposal or proposal[0] != proposal_id:
            raise HTTPException(409, "This change is no longer waiting for approval.")
        if approve:
            for path, new in proposal[1].items():
                backup = agent.save(path, new)
                project.backups.add(backup.relative_to(project.root).as_posix())
            store.save_progress(project.key, project.fixes, project.backups)
        del proposals[project.key]
    return {"applied": approve}


@app.get("/api/projects/{key}/download")
def download(project: Project = Depends(get_project)):
    buffer = io.BytesIO()
    with lock_for(project.key), zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(project.root.rglob("*")):
            name = path.relative_to(project.root).as_posix()
            if path.is_file() and name not in project.backups:
                archive.write(path, name)
    return Response(buffer.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="fixed_project.zip"'})


@app.delete("/api/projects/{key}")
def delete(project: Project = Depends(get_project)):
    with lock_for(project.key):
        row = store.project(project.key, project.user_id)
        if row:
            delete_project(row)
    return {"deleted": True}


@app.exception_handler(Exception)
def unexpected(request: Request, error: Exception):
    reference = getattr(request.state, "request_id", "unknown")
    log.error("%s Request failed", reference, exc_info=error)
    return JSONResponse(
        {"detail": f"Something went wrong on the server (reference {reference})."},
        status_code=500)