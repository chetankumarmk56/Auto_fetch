#!/usr/bin/env python3
"""Thin FastAPI wrapper around the portable `autofetch` pipeline.

Serves a small single-page UI plus a JSON API. Like `fetch.py`, this file owns
all web-specific concerns; the `autofetch` package stays free of any web
dependency and is unchanged.

Run:
    python -m uvicorn server:app --port 8000
    # then open http://localhost:8000

or simply:
    python server.py
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from autofetch import run_pipeline
from autofetch.config import ENV_OPENAI_KEY, ENV_SERPAPI_KEY, OUTPUT_DIR

# The web layer owns .env loading, exactly like the CLI does.
load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
OUTPUT_PATH = Path(OUTPUT_DIR)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("autofetch")

app = FastAPI(title="autofetch UI", docs_url="/api/docs")


class FetchRequest(BaseModel):
    manufacturer: str
    model: str
    no_cache: bool = False


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    """Serve the single-page UI."""
    return (WEB_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/health")
async def health() -> dict[str, bool]:
    """Report which API keys are configured, so the UI can warn up front."""
    return {
        "serpapi_key": bool(os.getenv(ENV_SERPAPI_KEY)),
        "openai_key": bool(os.getenv(ENV_OPENAI_KEY)),
    }


@app.post("/api/fetch")
async def api_fetch(req: FetchRequest) -> dict[str, Any]:
    """Run the pipeline for a manufacturer + model and return both doc results."""
    manufacturer = req.manufacturer.strip()
    model = req.model.strip()
    if not manufacturer or not model:
        raise HTTPException(status_code=400, detail="manufacturer and model are required")

    results = await run_pipeline(
        manufacturer,
        model,
        use_cache=not req.no_cache,
        logger=logger,
    )

    payload: dict[str, Any] = {"manufacturer": manufacturer, "model": model, "results": {}}
    for doc_type, result in results.items():
        data = result.to_dict()
        # Attach a browser-openable URL when a validated PDF was saved.
        local_path = data.get("local_path")
        data["download_url"] = f"/files/{Path(local_path).name}" if local_path else None
        payload["results"][doc_type] = data
    return payload


@app.get("/files/{name}")
async def files(name: str) -> FileResponse:
    """Serve a saved PDF for viewing. Basename-only to prevent path traversal."""
    safe = Path(name).name
    path = OUTPUT_PATH / safe
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(path, media_type="application/pdf", filename=safe)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=8000, reload=False)
