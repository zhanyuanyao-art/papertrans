"""HTTP API.

POST /v1/jobs                 multipart: file=<pdf>, plus optional form fields -> {"id": ...}
GET  /v1/jobs/{id}            status and progress
GET  /v1/jobs/{id}/result     ?format=html|md|json|pdf
Set PAPERTRANS_API_TOKEN to require "Authorization: Bearer <token>".
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse

from .pipeline import Options, run_job

_ID = re.compile(r"^[0-9a-f]{32}$")


def create_app(data_dir: Path) -> FastAPI:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="papertrans", version="0.1.0")
    pool = ThreadPoolExecutor(max_workers=int(os.environ.get("PAPERTRANS_JOB_WORKERS", "1")))

    def auth(authorization: str | None = Header(default=None)) -> None:
        token = os.environ.get("PAPERTRANS_API_TOKEN")
        if token and authorization != f"Bearer {token}":
            raise HTTPException(401, "invalid or missing token")

    def job_dir(job_id: str) -> Path:
        if not _ID.match(job_id) or not (data_dir / job_id).is_dir():
            raise HTTPException(404, "job not found")
        return data_dir / job_id

    @app.post("/v1/jobs", dependencies=[Depends(auth)])
    def create_job(
        file: UploadFile = File(...),
        source_lang: str = Form("en"),
        target_lang: str = Form("zh"),
        engine: str = Form("deepseek"),
        pages: str | None = Form(None),
        latex_formulas: bool = Form(False),
        references: bool = Form(False),
        bilingual: bool = Form(True),
        pdf: bool = Form(False),
    ):
        if not (file.filename or "").lower().endswith(".pdf"):
            raise HTTPException(400, "only PDF files are accepted")
        job_id = uuid.uuid4().hex
        d = data_dir / job_id
        d.mkdir()
        src = d / "source.pdf"
        with open(src, "wb") as f:
            shutil.copyfileobj(file.file, f)
        rng = None
        if pages:
            m = re.match(r"^(\d+)(?:-(\d+))?$", pages.strip())
            if not m:
                raise HTTPException(400, "pages must look like 3 or 1-20")
            rng = (int(m.group(1)), int(m.group(2) or m.group(1)))
        opt = Options(src=source_lang, tgt=target_lang, engine=engine, pages=rng, latex_formulas=latex_formulas,
                      translate_references=references, dual=bilingual, pdf=pdf)
        (d / "status.json").write_text(json.dumps({"state": "queued", "filename": file.filename}), "utf-8")

        def work() -> None:
            try:
                run_job(src, d, opt)
            except Exception:
                pass  # run_job has already recorded the failure in status.json

        pool.submit(work)
        return {"id": job_id, "state": "queued"}

    @app.get("/v1/jobs/{job_id}", dependencies=[Depends(auth)])
    def get_job(job_id: str):
        st = json.loads((job_dir(job_id) / "status.json").read_text("utf-8"))
        st.pop("outputs", None)
        return {"id": job_id, **st}

    @app.get("/v1/jobs/{job_id}/result", dependencies=[Depends(auth)])
    def get_result(job_id: str, format: str = "html"):
        d = job_dir(job_id)
        st = json.loads((d / "status.json").read_text("utf-8"))
        if st.get("state") != "done":
            raise HTTPException(409, f"job is {st.get('state')}")
        path = st.get("outputs", {}).get(format)
        if not path or not Path(path).exists():
            raise HTTPException(404, f"no {format} output for this job")
        return FileResponse(path, filename=f"{Path(st.get('filename', 'result')).stem}.{format}")

    return app
