"""Entrypoint for Vercel and uvicorn: `uvicorn index:app`.
The code lives in the `jobpilot` package (not `app/`, which clashes with the FastAPI instance name on Vercel)."""
from jobpilot.main import app  # noqa: F401
