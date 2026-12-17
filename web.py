"""Web app: upload a zipped Python project, approve fixes, download the result.

Run:  python -m uvicorn web:app
Then open http://127.0.0.1:8000
"""
import difflib
import io
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

import agent

MAX_UPLOAD = 10 * 1024 * 1024  # zip size
MAX_UNPACKED = 50 * 1024 * 1024
MAX_FILES = 1000
MAX_FIXES = 20  # AI suggestions per project, to control cost
MAX_PROJECTS = 20
EXPIRY = 3600  # seconds of inactivity before an upload is deleted

log = logging.getLogger("uvicorn.error")
app = FastAPI(title="AI Coding Agent")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

projects = {}
projects_lock = threading.Lock()
docker_slots = threading.BoundedSemaphore(2)  # containers running at once


class Project:
    def __init__(self, temp: Path, root: Path, entry: str, run: bool):
        self.temp, self.root, self.entry, self.run = temp, root, entry, run
        self.backups = set()  # copies we made; left out of the download
        self.proposal = None  # (id, {path: new text}, response)
        self.fixes = 0
        self.used = time.time()
        self.lock = threading.Lock()


@app.middleware("http")
async def protect(request: Request, call_next):
    # Other websites cannot send this header to us, which blocks forged requests.
    if request.method in ("POST", "DELETE") and request.headers.get("x-agent") != "1":
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    length = request.headers.get("content-length", "0")
    if length.isdigit() and int(length) > MAX_UPLOAD + 100_000:
        return JSONResponse({"detail": "The upload is too large."}, status_code=413)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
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


def remove_expired():
    for key, project in list(projects.items()):
        if time.time() - project.used > EXPIRY and not project.lock.locked():
            shutil.rmtree(project.temp, ignore_errors=True)
            del projects[key]


def find_entry(root: Path, files):
    """Guess which file starts the program, or None if it is unclear."""
    for name in ("main.py", "app.py", "run.py"):
        if name in files:
            return name
    marker = re.compile(rb"^if __name__ == .__main__.:", re.MULTILINE)
    starts = [name for name in files if marker.search((root / name).read_bytes())]
    return starts[0] if len(starts) == 1 else None


def get_project(key: str) -> Project:
    project = projects.get(key)
    if not project:
        raise HTTPException(404, "Project not found. Please upload it again.")
    project.used = time.time()
    return project


@app.get("/")
def home():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.post("/api/projects")
def upload(file: UploadFile, entry: str = Form(""), run: bool = Form(False)):
    data = file.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "The upload is too large.")

    temp = Path(tempfile.mkdtemp(prefix="agent-")).resolve()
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
        with projects_lock:
            remove_expired()
            if len(projects) >= MAX_PROJECTS:
                raise HTTPException(503, "The server is busy. Please try again later.")
            key = secrets.token_urlsafe(24)
            projects[key] = Project(temp, root, entry, run)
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
    project.proposal = (proposal_id, changes, response)
    return response


def next_step(project: Project):
    if project.proposal:
        return project.proposal[2]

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
def check(key: str):
    project = get_project(key)
    with project.lock:
        return next_step(project)


@app.post("/api/projects/{key}/decision")
def decide(key: str, proposal_id: str = Form(...), approve: bool = Form(...)):
    project = get_project(key)
    with project.lock:
        if not project.proposal or project.proposal[0] != proposal_id:
            raise HTTPException(409, "This change is no longer waiting for approval.")
        if approve:
            for path, new in project.proposal[1].items():
                project.backups.add(agent.save(path, new))
        project.proposal = None
    return {"applied": approve}


@app.get("/api/projects/{key}/download")
def download(key: str):
    project = get_project(key)
    buffer = io.BytesIO()
    with project.lock, zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(project.root.rglob("*")):
            if path.is_file() and path not in project.backups:
                archive.write(path, path.relative_to(project.root).as_posix())
    return Response(buffer.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="fixed_project.zip"'})


@app.delete("/api/projects/{key}")
def delete(key: str):
    project = get_project(key)
    with project.lock, projects_lock:
        shutil.rmtree(project.temp, ignore_errors=True)
        projects.pop(key, None)
    return {"deleted": True}


@app.exception_handler(Exception)
def unexpected(request: Request, error: Exception):
    log.error("Request failed", exc_info=error)
    return JSONResponse({"detail": "Something went wrong on the server."}, status_code=500)