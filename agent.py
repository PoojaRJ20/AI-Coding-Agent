"""Step 5: check a Python project, follow errors across files, and fix with permission.

Your code runs only inside Docker. A file changes only after you type y.
"""
import ast
import codecs
import difflib
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from pyflakes import messages
from pyflakes.checker import Checker

SKIP = {".git", ".venv", "venv", "__pycache__", "node_modules"}
MAX_TRIES = 5
SMALL_FILE = 150  # files up to this many lines are sent whole
WINDOW = 30  # lines sent on each side of an error in a large broken file
CONTEXT_LIMIT = 12000  # characters of related code, about 3,000 tokens
IMAGE = "python:3.12-slim"
TIMEOUT = 30
AI_TIMEOUT = 30  # seconds before moving to the next provider
OUTPUT_LIMIT = 20000  # bytes of program output kept in memory


def find_python_files(folder: Path):
    for path in sorted(folder.rglob("*.py")):
        if not path.is_symlink() and not SKIP.intersection(path.relative_to(folder).parts):
            yield path


def find_error(path: Path):
    """Return a description of what is wrong with a file, or None.

    The code is only read and parsed, never run.
    """
    try:
        source = path.read_bytes()
        compile(source, str(path), "exec")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
        return f"Syntax error: {error}"

    checker = Checker(ast.parse(source), filename=str(path))
    problems = [
        f"line {m.lineno}: {m.message % m.message_args}"
        for m in sorted(checker.messages, key=lambda m: m.lineno)
        if isinstance(m, (messages.UndefinedName, messages.UndefinedLocal))
    ]
    return "; ".join(problems) or None


def ask_gemini(prompt: str) -> str:
    from google import genai
    from google.genai import types

    # reads GEMINI_API_KEY; the timeout is in milliseconds
    client = genai.Client(http_options=types.HttpOptions(timeout=AI_TIMEOUT * 1000))
    reply = client.models.generate_content(model="gemini-3.5-flash", contents=prompt)
    return reply.text


def ask_groq(prompt: str) -> str:
    from groq import Groq

    client = Groq(timeout=AI_TIMEOUT, max_retries=0)  # reads GROQ_API_KEY
    reply = client.chat.completions.create(
        model="openai/gpt-oss-120b",
        messages=[{"role": "user", "content": prompt}],
    )
    return reply.choices[0].message.content


# Tried in this order. Add more providers here.
PROVIDERS = [("Gemini", ask_gemini), ("Groq", ask_groq)]


class AIError(Exception):
    """No provider could answer."""


def ask_ai(prompt: str) -> str:
    """Return the first successful answer, moving on if a provider fails."""
    for name, ask in PROVIDERS:
        try:
            start = time.perf_counter()
            answer = ask(prompt)
            if answer:
                print(f"(Answered by {name} in {time.perf_counter() - start:.1f}s)")
                return answer
            print(f"{name} returned an empty answer.")
        except Exception as error:  # limit reached, missing key, network, etc.
            print(f"{name} failed: {error}")
    raise AIError("All providers failed. Check your keys or try again later.")


def load(path: Path) -> str:
    """File text with plain newlines and a final newline."""
    text = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    return text if text.endswith("\n") else text + "\n"


def parse(text: str):
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def block_around(text: str, line: int):
    """(first, last) line numbers of the code to send for one error line."""
    total = len(text.splitlines())
    if total <= SMALL_FILE:
        return 1, total
    tree = parse(text)
    if tree:
        found = [
            (node.end_lineno - node.lineno, node.lineno, node.end_lineno)
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.lineno <= line <= node.end_lineno
        ]
        fitting = [item for item in found if item[0] < SMALL_FILE]
        if fitting:
            _, first, last = max(fitting)  # the biggest block that is still small
            return first, last
    return max(1, line - WINDOW), min(total, line + WINDOW)


def import_nodes(text: str):
    """Import statements, even from a file that has a syntax error elsewhere."""
    tree = parse(text)
    trees = [tree] if tree else [
        parse(line.strip()) for line in text.splitlines()
        if line.strip().startswith(("import ", "from "))
    ]
    return [
        node for t in trees if t for node in ast.walk(t)
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ]


def imported_files(folder: Path, path: Path, text: str):
    """Other files of this project that a file imports."""
    found = []
    for node in import_nodes(text):
        bases = [path.parent, folder]
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        else:
            prefix = node.module + "." if node.module else ""
            modules = [node.module or ""] + [prefix + a.name for a in node.names]
            if node.level:
                bases = [path.parents[node.level - 1]]
        for module in filter(None, modules):
            for base in bases:
                target = base.joinpath(*module.split("."))
                for file in (target.with_suffix(".py"), target / "__init__.py"):
                    file = file.resolve()
                    if file.is_file() and file.is_relative_to(folder) and file not in found:
                        found.append(file)
    return found


def definitions(text: str):
    """(name, first line, last line) of everything defined at the top level."""
    tree = parse(text)
    if not tree:  # broken file: find the def and class lines by pattern
        return [
            (m[1], number, number)
            for number, line in enumerate(text.splitlines(), 1)
            if (m := re.match(r"(?:async def|def|class) (\w+)", line))
        ]
    result = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            result.append((node.name, node.lineno, node.end_lineno))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    result.append((target.id, node.lineno, node.end_lineno))
    return result


def build_context(folder: Path, locations, error: str) -> str:
    """Collect the code around the error, then the related code in other files."""
    sections, seen, size = [], set(), 0

    def add(path, first, last, required=False):
        nonlocal size
        if (path, first, last) in seen:
            return ""
        code = "\n".join(load(path).splitlines()[first - 1:last])
        if not required and size + len(code) > CONTEXT_LIMIT:
            return ""
        seen.add((path, first, last))
        size += len(code)
        name = path.relative_to(folder).as_posix()
        sections.append(f"### {name} (lines {first}-{last})\n{code}")
        return code

    # 1. The code where the error happened.
    queue = []
    for path, line in locations:
        code = add(path, *block_around(load(path), line), required=True)
        queue.append((path, code, 0))

    # 2. The import lines of those files.
    for path in dict.fromkeys(path for path, _ in locations):
        for node in import_nodes(load(path)):
            if len(load(path).splitlines()) > SMALL_FILE and parse(load(path)):
                add(path, node.lineno, node.end_lineno)

    # 3. Related code in imported files, following imports two steps deep.
    while queue:
        path, code, depth = queue.pop(0)
        words = set(re.findall(r"\w+", code))
        for other in imported_files(folder, path, load(path)):
            text = load(other)
            total = len(text.splitlines())
            if total <= SMALL_FILE:
                blocks = [(1, total)]
            else:
                names = definitions(text)
                blocks = [(a, b) for n, a, b in names if n in words]
                # A misspelled name matches nothing, so show what does exist.
                blocks = blocks or [(a, a) for _, a, _ in names]
            for first, last in blocks:
                new_code = add(other, first, last)
                if new_code and depth < 1:
                    queue.append((other, new_code, depth + 1))

    # 4. Names mentioned in the error that are defined in files not imported yet.
    wanted = re.findall(r"'(\w+)'", error)
    for other in find_python_files(folder):
        for name, first, last in definitions(load_safe(other)):
            if difflib.get_close_matches(name, wanted, n=1, cutoff=0.8):
                add(other, first, last)

    return "\n\n".join(sections)


def load_safe(path: Path) -> str:
    try:
        return load(path)
    except UnicodeDecodeError:
        return ""


BLOCK = re.compile(
    r"^FILE: *(.+?) *\n(?:```\w*\n)?<<<<<<< SEARCH\n(.*?)^=======\n(.*?)^>>>>>>> REPLACE",
    re.MULTILINE | re.DOTALL,
)


def apply_edits(folder: Path, answer: str):
    """Turn the AI's reply into {path: new text}. Raise ValueError if unsafe."""
    allowed = {p.relative_to(folder).as_posix(): p for p in find_python_files(folder)}
    changes = {}
    for name, search, replace in BLOCK.findall(answer.replace("\r\n", "\n")):
        path = allowed.get(name.strip("`* "))
        if not path:
            raise ValueError(f"{name} is not a Python file in this project.")
        text = changes.get(path) or load(path)
        if not search or ("\n" + text).count("\n" + search) != 1:
            raise ValueError(f"The SEARCH text must appear exactly once in {name}.")
        changes[path] = ("\n" + text).replace("\n" + search, "\n" + replace, 1)[1:]
    if not changes:
        raise ValueError("No edit block in the required format.")
    for path, new in changes.items():
        if parse(load(path)) and not parse(new):
            raise ValueError(f"The edit would break the syntax of {path.name}.")
    return changes


def suggest_fix(folder: Path, locations, error: str):
    """Ask the AI for small edits, in whichever file the cause is."""
    prompt = (
        "Fix the error in this Python project. The cause may be in a different file "
        "from the one where it appears. Change as little as possible. You see only "
        "parts of the files. Reply only with edit blocks in exactly this format, "
        "one FILE line for each block:\n"
        "FILE: path/to/file.py\n<<<<<<< SEARCH\nexact lines to replace\n"
        "=======\nnew lines\n>>>>>>> REPLACE\n"
        "SEARCH must be copied exactly, with indentation, and be unique in the file.\n\n"
        f"Error:\n{error}\n\nCode:\n{build_context(folder, locations, error)}"
    )
    for _ in range(2):
        answer = ask_ai(prompt)
        try:
            return apply_edits(folder, answer)
        except (ValueError, UnicodeDecodeError) as problem:
            print(f"Could not use that reply: {problem}")
            prompt += f"\n\nYour last reply was rejected: {problem}"
    return {}


def show_diff(folder: Path, path: Path, new: str):
    name = path.relative_to(folder).as_posix()
    print(f"\nProposed change to {name}:")
    for line in difflib.unified_diff(
        load(path).splitlines(), new.splitlines(), "before", "after", lineterm=""
    ):
        print(line)


def backup_path(path: Path) -> Path:
    """A backup name that does not overwrite an earlier backup."""
    backup = path.with_name(path.name + ".bak")
    number = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak{number}")
        number += 1
    return backup


def save(path: Path, new: str) -> Path:
    """Write the new text and return the backup of the old file."""
    original = path.read_bytes()
    backup = backup_path(path)
    backup.write_bytes(original)
    if b"\r\n" in original:  # keep Windows line endings
        new = new.replace("\n", "\r\n")
    encoding = "utf-8-sig" if original.startswith(codecs.BOM_UTF8) else "utf-8"
    path.write_bytes(new.encode(encoding))
    return backup


def propose(folder: Path, locations, error: str):
    """{path: new text} for the files the AI wants to change."""
    changes = suggest_fix(folder, locations, error)
    return {p: new for p, new in changes.items() if new.rstrip() != load(p).rstrip()}


def error_locations(path: Path, error: str):
    lines = [int(n) for n in re.findall(r"line (\d+)", error)] or [1]
    return [(path, n) for n in lines[:5]]


def apply_fix(folder: Path, locations, error: str) -> bool:
    """Suggest a fix, show it, and save it only if the user agrees."""
    try:
        changes = propose(folder, locations, error)
    except UnicodeDecodeError:
        print("Skipped: the file is not UTF-8 text.")
        return False
    if not changes:
        print("No change was suggested.")
        return False
    for path, new in changes.items():
        show_diff(folder, path, new)
    if input("\nApply this change? (y/n): ").strip().lower() != "y":
        print("Not changed.")
        return False
    for path, new in changes.items():
        backup = save(path, new)
        print(f"Saved {path.name}. Original kept as {backup.name}")
    return True


def fix_file(folder: Path, path: Path) -> bool:
    """Fix one file, asking before every change. Return True if it now passes."""
    for _ in range(MAX_TRIES):
        error = find_error(path)
        if not error:
            return True
        print(f"\nError in {path.relative_to(folder).as_posix()}: {error}")
        if not apply_fix(folder, error_locations(path, error), error):
            return False
    return find_error(path) is None


def ensure_image() -> bool:
    """Download the Python image if it is missing. False if Docker is unavailable."""
    try:
        if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0:
            return True
        print("Downloading the Python image (first time only)...")
        return subprocess.run(["docker", "pull", IMAGE]).returncode == 0
    except FileNotFoundError:
        return False


def keep_tail(stream, buffer: bytearray):
    """Read a stream to the end, keeping only its last OUTPUT_LIMIT bytes."""
    while chunk := stream.read(4096):
        buffer.extend(chunk)
        del buffer[:-OUTPUT_LIMIT]


def run_in_docker(folder: Path, entry: str, on_tick=None):
    """Run one file in a locked-down container.

    Return (exit code, output, error text, seconds). The exit code is None on
    timeout. The project is read-only and the container has no network or keys.
    """
    name = f"agent-{uuid.uuid4().hex[:8]}"
    command = [
        "docker", "run", "--rm", "--name", name,
        "--network", "none", "--memory", "256m", "--memory-swap", "256m",
        "--cpus", "1", "--pids-limit", "64", "--cap-drop", "ALL", "--read-only",
        "--security-opt", "no-new-privileges", "--user", "65534:65534",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "--mount", f"type=bind,source={folder},target=/app,readonly",
        "-w", "/app", IMAGE, "python", entry,
    ]
    start = time.perf_counter()
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    output, errors = bytearray(), bytearray()
    readers = [
        threading.Thread(target=keep_tail, args=(process.stdout, output), daemon=True),
        threading.Thread(target=keep_tail, args=(process.stderr, errors), daemon=True),
    ]
    for reader in readers:
        reader.start()

    timed_out = False
    while process.poll() is None:
        time.sleep(0.2)
        elapsed = time.perf_counter() - start
        if on_tick:
            on_tick(elapsed)
        if elapsed > TIMEOUT:
            timed_out = True
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
            process.kill()
            break
    process.wait()
    for reader in readers:
        reader.join(timeout=5)

    def text(data):
        return bytes(data).decode("utf-8", errors="replace").replace("\r\n", "\n")

    seconds = time.perf_counter() - start
    if timed_out:
        return None, text(output), f"Stopped after {TIMEOUT} seconds.", seconds
    return process.returncode, text(output), text(errors), seconds


def unfixable_reason(code, errors: str):
    """Why a failed run cannot be fixed by editing the code, or None."""
    if code is None:
        return "The program took too long and was stopped."
    if code == 125:
        return "Docker could not start the program."
    if "EOFError" in errors:
        return "The program waits for keyboard input, which this agent can't give yet."
    if "ModuleNotFoundError" in errors:
        return "A module is missing. Installing libraries isn't supported yet."
    return None


def failing_places(folder: Path, traceback: str):
    """Every (file, line) of the user's project named in the traceback."""
    places = []
    for name, line in re.findall(r'File "/app/([^"]+)", line (\d+)', traceback):
        path = (folder / name).resolve()
        if path.is_relative_to(folder) and path.is_file():
            places.append((path, int(line)))
    return list(dict.fromkeys(places))[-5:]


def run_and_fix(folder: Path, entry: str):
    """Run the program, and fix run-time errors one at a time."""
    if input(f"\nRun {entry} inside Docker? (y/n): ").strip().lower() != "y":
        return
    if not ensure_image():
        print("Docker is not available. Is Docker Desktop running?")
        return

    def tick(elapsed):
        print(f"\rRunning... {elapsed:.1f}s", end="", flush=True)

    for attempt in range(MAX_TRIES + 1):
        code, output, errors, seconds = run_in_docker(folder, entry, tick)
        print(f"\rRun time: {seconds:.2f} seconds")
        if output:
            print(f"Program output:\n{output[-3000:]}")
        if code == 0:
            print(f"{entry} ran without errors.")
            return
        print(f"\nThe program failed:\n{errors[-3000:]}")
        if reason := unfixable_reason(code, errors):
            print(reason)
            return
        places = failing_places(folder, errors)
        if not places or attempt == MAX_TRIES:
            print("Could not fix this automatically.")
            return
        if not apply_fix(folder, places, errors[-3000:]):
            return


def main():
    if len(sys.argv) not in (2, 3) or not Path(sys.argv[1]).is_dir():
        sys.exit("Usage: python agent.py <project_folder> [file_to_run]")
    folder = Path(sys.argv[1]).resolve()
    entry = sys.argv[2].replace("\\", "/") if len(sys.argv) == 3 else None
    if entry and not (folder / entry).is_file():
        sys.exit(f"{entry} was not found inside the project folder.")

    files = list(find_python_files(folder))
    print(f"Checking {len(files)} Python files...")

    broken = [path for path in files if find_error(path)]
    if broken:
        print(f"{len(broken)} file(s) have errors.")
        fixed = sum(fix_file(folder, path) for path in broken)
        print(f"\n{fixed} of {len(broken)} file(s) now pass the checks.")
        if fixed < len(broken):
            return
    else:
        print("No syntax errors or undefined names found.")

    if entry:
        run_and_fix(folder, entry)


if __name__ == "__main__":
    try:
        main()
    except AIError as error:
        sys.exit(str(error))