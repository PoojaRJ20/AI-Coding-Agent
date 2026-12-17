# AI Coding Agent

Finds errors in a Python project, suggests fixes, and applies them only with your approval.

## Run the web app (Windows Command Prompt)

    pip install -r requirements.txt
    set GEMINI_API_KEY=your-gemini-key
    set GROQ_API_KEY=your-groq-key
    python -m uvicorn web:app

Open http://127.0.0.1:8000. Keep Docker Desktop running if you want programs run.

## Command line

    python agent.py <project_folder> [file_to_run]

## Tests

    pip install -r requirements-dev.txt
    python -m pytest

## Before going public

This version is for one computer. Do not expose it to the internet until it has:

1. User accounts, HTTPS and per-user rate limits.
2. A database and a job queue (uploads are now tracked in memory and lost on restart).
3. A separate sandbox server with stronger isolation, such as gVisor or Firecracker.
4. Paid AI plans and a privacy notice about code sent to providers.
5. Scheduled deletion of uploads, monitoring and logs.

Also not supported yet: installing a project's libraries, and languages other than Python.