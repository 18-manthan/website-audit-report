from __future__ import annotations

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from rq.job import Job

from app.audit_engine import run_audit
from app.exporters import build_docx, build_pdf
from app.models import AuditRequest, AuditStartResponse, AuditStatusResponse
from app.queue import get_queue, get_redis


app = FastAPI(title="Agentic AI Website Audit Generator", version="0.1.0")

templates = Jinja2Templates(directory="app/templates")
app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/api/audits", response_model=AuditStartResponse)
def start_audit(req: AuditRequest):
    q = get_queue()
    job = q.enqueue(run_audit, str(req.url), req.depth, req.include_screenshots)
    return AuditStartResponse(job_id=job.id)


@app.get("/api/audits/{job_id}", response_model=AuditStatusResponse)
def audit_status(job_id: str):
    job = Job.fetch(job_id, connection=get_redis())
    status = job.get_status()
    if status == "failed":
        return AuditStatusResponse(job_id=job_id, status=status, error=str(job.exc_info))
    if status == "finished":
        return AuditStatusResponse(job_id=job_id, status=status, result=job.result)
    return AuditStatusResponse(job_id=job_id, status=status)


@app.get("/api/audits/{job_id}/report.md")
def audit_report_markdown(job_id: str):
    job = Job.fetch(job_id, connection=get_redis())
    if job.get_status() != "finished":
        return JSONResponse({"error": "Report not ready", "status": job.get_status()}, status_code=409)
    md = (job.result or {}).get("report_markdown")
    if not md:
        return JSONResponse({"error": "No markdown report found"}, status_code=404)
    return PlainTextResponse(md, media_type="text/markdown; charset=utf-8")


@app.get("/api/audits/{job_id}/report.docx")
def audit_report_docx(job_id: str):
    job = Job.fetch(job_id, connection=get_redis())
    if job.get_status() != "finished":
        return JSONResponse({"error": "Report not ready", "status": job.get_status()}, status_code=409)
    result = job.result or {}
    docx_bytes = build_docx(result)
    filename = "website-audit-report.docx"
    return Response(
        content=docx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/audits/{job_id}/report.pdf")
def audit_report_pdf(job_id: str):
    job = Job.fetch(job_id, connection=get_redis())
    if job.get_status() != "finished":
        return JSONResponse({"error": "Report not ready", "status": job.get_status()}, status_code=409)
    result = job.result or {}
    pdf_bytes = build_pdf(result)
    filename = "website-audit-report.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/ui/generate", response_class=HTMLResponse)
def ui_generate(
    request: Request,
    url: str = Form(...),
    depth: int = Form(10),
    include_screenshots: bool = Form(False),
):
    q = get_queue()
    job = q.enqueue(run_audit, url, int(depth), bool(include_screenshots))
    return templates.TemplateResponse("run.html", {"request": request, "job_id": job.id})

