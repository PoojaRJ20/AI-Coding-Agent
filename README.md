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

## Settings

| Variable | Meaning | Default |
|---|---|---|
| `AGENT_DATA` | Folder for the database and uploads | `data` |
| `DAILY_FIX_LIMIT` | AI suggestions per user per day (resets at midnight UTC) | 30 |
| `ALLOW_SIGNUP` | `0` stops new accounts | `1` |
| `COOKIE_SECURE` | `1` when served over HTTPS | off |
| `TOTAL_FIX_LIMIT` | AI suggestions per day for all users together | 200 |

Run one server process only: waiting fixes and login limits are kept in memory.

## Operations

- Logs: `data/agent.log`. Each error message shows a reference that you can search for there.
- Health check: http://127.0.0.1:8000/health returns 200 when everything works.
- Tests run automatically on GitHub after every push.

## Before going public

1. A separate sandbox server with stronger isolation, such as gVisor or Firecracker.
2. HTTPS, with `COOKIE_SECURE=1`.
3. Password reset for users who forget it.
4. Paid AI plans and a privacy notice about code sent to providers.
5. A job queue, data backups and monitoring alerts.

Also not supported yet: installing a project's libraries, and languages other than Python.