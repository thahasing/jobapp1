import hmac
import json
import re
import subprocess
import traceback
from contextlib import asynccontextmanager
import sys
import threading
import time
from pathlib import Path

from fastapi import Depends, FastAPI, File, Header, HTTPException, Response, UploadFile
from fastapi import Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import ats, auth, config, db, discovery, extras, mailer, pipeline, profiles
from . import tailor as tailor_mod
from .auth import current_user
from .config import ROOT

STATIC = Path(__file__).parent / "static"
_login_fail: dict[str, list[float]] = {}


def _all_users():
    us = db.rows("SELECT id, email, profile_yaml, settings_json FROM users WHERE profile_yaml IS NOT NULL")
    for u in us:
        u["settings"] = json.loads(u.pop("settings_json") or "{}")
    return us


def _daily_discovery():
    time.sleep(30)
    while True:
        try:
            us = _all_users()
            if us:
                discovery.run(us)
        except Exception as e:
            print("discovery error:", e)
        time.sleep(24 * 3600)


@asynccontextmanager
async def lifespan(_app):
    if not config.SETUP_ERRORS:
        try:
            db.init()
        except Exception as e:
            config.SETUP_ERRORS.append(f"Can't connect to the database: {type(e).__name__}: {str(e)[:200]}")
    if not config.ON_VERCEL:   # serverless: no background threads; cron endpoints do this work
        mailer.start_worker()
        threading.Thread(target=_daily_discovery, daemon=True).start()
    yield


app = FastAPI(title="JobPilot", lifespan=lifespan)


@app.middleware("http")
async def setup_guard(request: Request, call_next):
    """Missing configuration -> a readable setup page instead of a 500."""
    if config.SETUP_ERRORS:
        items = "".join(f"<li>{e}</li>" for e in config.SETUP_ERRORS)
        if request.url.path.startswith("/api") or request.url.path == "/healthz":
            return JSONResponse({"ok": False, "setup_errors": config.SETUP_ERRORS}, status_code=503)
        return HTMLResponse(f"""<html><body style="font-family:system-ui;background:#0e0f11;color:#e8e6e1;padding:40px;max-width:720px">
<h2>JobPilot needs setup</h2><ul>{items}</ul>
<p>Vercel → your project → Settings → Environment Variables, then redeploy.</p></body></html>""", status_code=503)
    try:
        return await call_next(request)
    except Exception as e:  # log the real error to Vercel's runtime logs, show something useful
        traceback.print_exc()
        return JSONResponse({"detail": f"Server error: {type(e).__name__}: {str(e)[:200]}"}, status_code=500)


# ---------- scheduled jobs (Vercel Cron / external cron) ----------

def _cron_ok(authorization: str | None, key: str | None):
    if not config.CRON_SECRET:
        raise HTTPException(503, "Set CRON_SECRET to enable scheduled jobs")
    supplied = (authorization or "").removeprefix("Bearer ").strip() or (key or "")
    if not hmac.compare_digest(supplied, config.CRON_SECRET):
        raise HTTPException(401, "bad cron secret")


@app.get("/api/cron/mail")
def cron_mail(authorization: str | None = Header(default=None), key: str | None = None):
    _cron_ok(authorization, key)
    return mailer.run_due()


@app.get("/api/cron/discover")
def cron_discover(authorization: str | None = Header(default=None), key: str | None = None):
    _cron_ok(authorization, key)
    us = _all_users()
    return discovery.run(us) if us else {"new": 0, "note": "no users with profiles"}


@app.get("/healthz")
def healthz():
    db.one("SELECT 1 x")
    return {"ok": True, "database": "postgres" if db.PG else "sqlite"}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


# ---------- auth ----------

class Creds(BaseModel):
    email: str
    password: str


def _set_cookie(resp: Response, tok: str):
    resp.set_cookie("jp_session", tok, httponly=True, samesite="lax", secure=config.HOSTED, max_age=30 * 86400)


@app.post("/api/signup")
def signup(c: Creds, resp: Response):
    if not config.ALLOW_SIGNUP:
        raise HTTPException(403, "Sign-ups are closed on this server")
    uid = auth.signup(c.email, c.password)
    _set_cookie(resp, auth.new_session(uid))
    return {"ok": True}


@app.post("/api/login")
def login(c: Creds, resp: Response):
    key = c.email.strip().lower()
    recent = [t for t in _login_fail.get(key, []) if time.time() - t < 300]
    if len(recent) >= 5:
        raise HTTPException(429, "Too many attempts. Try again in 5 minutes.")
    try:
        uid = auth.login(c.email, c.password)
    except HTTPException:
        _login_fail[key] = recent + [time.time()]
        raise
    _login_fail.pop(key, None)
    _set_cookie(resp, auth.new_session(uid))
    return {"ok": True}


@app.post("/api/logout")
def logout(resp: Response, u=Depends(current_user)):
    db.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))
    resp.delete_cookie("jp_session")
    return {"ok": True}


@app.get("/api/me")
def me(u=Depends(current_user)):
    p = profiles.get_profile(u)
    s = profiles.public_settings(u)
    return {"email": u["email"], "has_profile": bool(p), "name": (p or {}).get("name"),
            "profile_warnings": profiles.validate(p) if p else [],
            "server": {"claude": tailor_mod.llm.available() and not tailor_mod.AI_ERROR["msg"], "ai_provider": (tailor_mod.llm.providers() or [""])[0], "ai_error": tailor_mod.AI_ERROR["msg"], "aggregator": bool(config.RAPIDAPI_KEY or config.ADZUNA_APP_ID),
                       "hosted": config.HOSTED, "target": config.TARGET_SCORE},
            "gmail": s["gmail_connected"], "campaign": u["campaign"], "mail_status": u["mail_status"] or "",
            "sent_today": mailer.sent_today(u), "cap_today": mailer.today_cap(u)}


# ---------- profile + settings ----------

@app.get("/api/profile")
def get_profile(u=Depends(current_user)):
    return {"yaml": u["profile_yaml"] or profiles.TEMPLATE}


class ProfileIn(BaseModel):
    yaml: str


@app.put("/api/profile")
def put_profile(body: ProfileIn, u=Depends(current_user)):
    if len(body.yaml) > 100_000:
        raise HTTPException(400, "Profile too large")
    return profiles.save_profile(u["id"], body.yaml)


@app.post("/api/profile/import")
async def import_profile(f: UploadFile = File(...), u=Depends(current_user)):
    raw = await f.read()
    if len(raw) > 5_000_000:
        raise HTTPException(400, "File too large (5 MB max)")
    return profiles.import_resume(u["id"], f.filename or "resume", raw)


@app.get("/api/settings")
def get_settings(u=Depends(current_user)):
    return profiles.public_settings(u)


@app.put("/api/settings")
def put_settings(body: dict, u=Depends(current_user)):
    if body.get("gmail_app_password"):
        mailer.verify_gmail(body.get("gmail_address") or profiles.get_settings(u)["gmail_address"], body["gmail_app_password"])
    return profiles.save_settings(u, body)


# ---------- jobs ----------

@app.get("/api/jobs")
def jobs(min_score: float = 0, status: str = "", u=Depends(current_user)):
    return pipeline.list_jobs(u, min_score, status)


@app.post("/api/discover")
def discover(u=Depends(current_user)):
    profiles.require_profile(u)
    last = db.one("SELECT last_discover_at FROM users WHERE id=?", (u["id"],))["last_discover_at"] or 0
    if time.time() - last < 600:
        raise HTTPException(429, "Searched recently. Try again in a few minutes (new jobs are also pulled daily).")
    db.execute("UPDATE users SET last_discover_at=? WHERE id=?", (time.time(), u["id"]))
    return discovery.run([u])


@app.get("/api/boards/check")
def boards(u=Depends(current_user)):
    return discovery.check_boards(u)


@app.post("/api/jobs/{job_id}/tailor")
def tailor_job(job_id: int, u=Depends(current_user)):
    return pipeline.build_for_job(u, job_id)


class StatusIn(BaseModel):
    status: str


@app.post("/api/jobs/{job_id}/status")
def set_status(job_id: int, s: StatusIn, u=Depends(current_user)):
    if s.status not in STATUSES:
        raise HTTPException(400, "bad status")
    fields = {"status": s.status}
    if s.status in ("applied", "interview", "offer"):
        cur = db.one("SELECT applied_at FROM user_jobs WHERE user_id=? AND job_id=?", (u["id"], job_id))
        if not cur or not cur["applied_at"]:
            fields["applied_at"] = time.strftime("%Y-%m-%d")
    pipeline.upsert(u["id"], job_id, **fields)
    return {"ok": True}


STATUSES = ("new", "tailored", "autofilled", "applied", "interview", "offer", "rejected", "skipped")


@app.get("/api/jobs/{job_id}")
def job_detail(job_id: int, u=Depends(current_user)):
    return extras.detail(u, job_id)


class NotesIn(BaseModel):
    notes: str = ""
    follow_up: str = ""


@app.put("/api/jobs/{job_id}/notes")
def job_notes(job_id: int, n: NotesIn, u=Depends(current_user)):
    extras._job(u, job_id)
    if n.follow_up and not re.match(r"^\d{4}-\d{2}-\d{2}$", n.follow_up):
        raise HTTPException(400, "follow_up must be YYYY-MM-DD")
    pipeline.upsert(u["id"], job_id, notes=n.notes[:5000], follow_up=n.follow_up or None)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/cover-letter")
def job_cover_letter(job_id: int, u=Depends(current_user)):
    return extras.cover_letter(u, job_id)


@app.post("/api/jobs/{job_id}/interview-prep")
def job_interview_prep(job_id: int, u=Depends(current_user)):
    return {"questions": extras.interview_prep(u, job_id)}


class BulkIn(BaseModel):
    min_score: float = 85
    limit: int = 5


@app.post("/api/jobs/bulk-tailor")
def bulk_tailor(b: BulkIn, u=Depends(current_user)):
    """Tailor the best untailored jobs in one go (capped to stay inside the serverless time limit)."""
    profiles.require_profile(u)
    todo = [j for j in pipeline.list_jobs(u, b.min_score) if j["status"] == "new"][:max(1, min(b.limit, 8))]
    done, t0 = [], time.time()
    for j in todo:
        if time.time() - t0 > 200:
            break
        r = pipeline.build_for_job(u, j["id"])
        done.append({"id": j["id"], "title": j["title"], "company": j["company"], "score": r["score"]})
    return {"tailored": done, "remaining": max(0, len(todo) - len(done))}


@app.get("/api/stats")
def get_stats(u=Depends(current_user)):
    return extras.stats(u)


@app.get("/api/export.csv")
def export(u=Depends(current_user)):
    return Response(extras.export_csv(u), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="jobpilot_applications.csv"'})


@app.post("/api/jobs/{job_id}/apply")
def apply(job_id: int, u=Depends(current_user)):
    if config.HOSTED:
        raise HTTPException(400, "Autofill only works when JobPilot runs on your own computer. Download the resume and open the job link.")
    j = db.one("SELECT resume_pdf FROM user_jobs WHERE user_id=? AND job_id=?", (u["id"], job_id))
    if not j or not j["resume_pdf"]:
        raise HTTPException(400, "Tailor the resume first")
    subprocess.Popen([sys.executable, "-m", "jobpilot.apply", str(u["id"]), str(job_id)], cwd=ROOT)
    return {"ok": True, "message": "Browser opening. Standard fields fill automatically; you answer the rest and submit."}


class TailorIn(BaseModel):
    jd: str
    title: str = ""
    company: str = ""
    url: str = ""


@app.post("/api/tailor")
def tailor_custom(t: TailorIn, u=Depends(current_user)):
    p = profiles.require_profile(u)
    if len(t.jd) > 40_000:
        raise HTTPException(400, "JD too long")
    res = pipeline.build(p, u["id"], t.jd, t.title, t.company, t.url)
    if t.url:
        j = db.one("SELECT id FROM jobs WHERE url=?", (t.url,))
        jid = j["id"] if j else db.execute(
            "INSERT INTO jobs (source, company, title, url, ats, description, added_by) VALUES ('manual',?,?,?,?,?,?)",
            (t.company, t.title, t.url, ats.detect(t.url), t.jd, u["id"]))
        pipeline.upsert(u["id"], jid, score=res["score"], max_score=res["max_score"], resume_pdf=res["pdf"],
                        resume_docx=res["docx"], gaps=json.dumps(res["gaps"]), status="tailored")
    return res


@app.get("/api/file")
def file(id: str, inline: int = 0, u=Depends(current_user)):
    f = db.get_file(u["id"], id)
    if not f:
        raise HTTPException(404)
    disp = "inline" if inline and f["mime"] == "application/pdf" else "attachment"
    return Response(f["data"], media_type=f["mime"], headers={"Content-Disposition": f'{disp}; filename="{f["name"]}"'})


# ---------- cold mail ----------

@app.post("/api/contacts/upload")
async def upload(f: UploadFile = File(...), u=Depends(current_user)):
    raw = await f.read()
    if len(raw) > 2_000_000:
        raise HTTPException(400, "CSV too large")
    return mailer.import_csv(u["id"], raw)


@app.get("/api/contacts")
def contacts(u=Depends(current_user)):
    return db.rows("SELECT * FROM contacts WHERE user_id=? ORDER BY id DESC", (u["id"],))


@app.post("/api/contacts/draft")
def draft_all(u=Depends(current_user)):
    profiles.require_profile(u)
    ids = [r["id"] for r in db.rows("SELECT id FROM contacts WHERE user_id=? AND status='draft' AND (body IS NULL OR body='') LIMIT 100",
                                    (u["id"],))]
    for i in ids:
        mailer.draft(u, i)
    return {"drafted": len(ids)}


class ContactEdit(BaseModel):
    subject: str
    body: str


@app.put("/api/contacts/{cid}")
def edit_contact(cid: int, e: ContactEdit, u=Depends(current_user)):
    db.execute("UPDATE contacts SET subject=?, body=? WHERE id=? AND user_id=? AND status='draft'", (e.subject, e.body, cid, u["id"]))
    return {"ok": True}


@app.delete("/api/contacts/{cid}")
def stop_contact(cid: int, u=Depends(current_user)):
    db.execute("UPDATE contacts SET status='stopped', next_send_at=NULL WHERE id=? AND user_id=?", (cid, u["id"]))
    return {"ok": True}


@app.post("/api/campaign/start")
def campaign_start(u=Depends(current_user)):
    addr, pw = mailer.creds(u)
    if not (addr and pw):
        raise HTTPException(400, "Connect your Gmail in Settings first")
    profiles.require_profile(u)
    rows = db.rows("SELECT id FROM contacts WHERE user_id=? AND status='draft' AND body IS NOT NULL AND body != ''", (u["id"],))
    for r in rows:
        db.execute("UPDATE contacts SET status='queued', next_send_at=? WHERE id=?", (mailer.utcnow().isoformat(), r["id"]))
    db.execute("UPDATE users SET campaign='on' WHERE id=?", (u["id"],))
    return {"queued": len(rows)}


@app.post("/api/campaign/stop")
def campaign_stop(u=Depends(current_user)):
    db.execute("UPDATE users SET campaign='off' WHERE id=?", (u["id"],))
    return {"ok": True}


app.mount("/static", StaticFiles(directory=STATIC), name="static")
