"""Cover letters, interview prep, dashboard stats, CSV export."""
import csv
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException

from . import db, profiles, scorer, tailor
from .config import OUTPUT


SOFT = {"dashboards", "kpis", "testing", "git", "rest apis", "ai agents", "data pipelines", "agile", "stakeholder management"}


def pretty(p: dict, terms: list[str], skip_soft=True) -> list[str]:
    """Canonical lowercase terms -> how the user writes them (AWS, PostgreSQL, LangGraph)."""
    names = {s.lower(): s for items in (p.get("skills") or {}).values() for s in items}
    out = []
    for t in terms:
        if skip_soft and t in SOFT:
            continue
        out.append(names.get(t) or (t.upper() if len(t) <= 4 else t[:1].upper() + t[1:]))
    return out


def _job(user: dict, job_id: int) -> dict:
    j = db.one("""SELECT j.*, uj.status, uj.score, uj.max_score, uj.notes, uj.follow_up, uj.applied_at,
                         uj.resume_pdf, uj.resume_docx, uj.gaps, uj.cover_letter, uj.interview_prep
                  FROM jobs j LEFT JOIN user_jobs uj ON uj.job_id=j.id AND uj.user_id=?
                  WHERE j.id=? AND (j.added_by IS NULL OR j.added_by=?)""", (user["id"], job_id, user["id"]))
    if not j:
        raise HTTPException(404, "Job not found")
    return j


def detail(user: dict, job_id: int) -> dict:
    j = _job(user, job_id)
    p = profiles.get_profile(user)
    if p:
        sc = scorer.max_score(p, j["description"] or "", j["title"])
        j["matched"], j["gaps"] = pretty(p, sc["matched"], False), pretty(p, sc["missing"], False)
    for k in ("interview_prep",):
        j[k] = json.loads(j[k]) if j.get(k) else None
    return j


# ---------- cover letter ----------

def _fallback_letter(p: dict, j: dict, matched: list[str]) -> str:
    head = (p.get("headlines") or [""])[0]
    exp = (p.get("experience") or [{}])[0]
    bullets = [b["text"] for b in exp.get("bullets", [])][:2]
    skills = ", ".join(matched[:6])
    lines = [
        "Dear Hiring Team,",
        "",
        f"I'm applying for the {j['title']} role at {j['company']}. I'm {('an ' if head[:1].lower() in 'aeiou' else 'a ') + head if head else 'a candidate'}"
        + (f" and my work lines up closely with what you've described, especially {skills}." if skills else "."),
        "",
    ]
    if exp:
        lines.append(f"Most recently, as {exp.get('title', '')} at {exp.get('company', '')}, I:")
        lines += [f"- {b}" for b in bullets]
        lines.append("")
    lines += [f"I'd welcome the chance to talk about how I can contribute to {j['company']}. Thank you for your time.",
              "", "Sincerely,", p.get("name", "")]
    return "\n".join(lines)


def cover_letter(user: dict, job_id: int) -> dict:
    p = profiles.require_profile(user)
    j = _job(user, job_id)
    sc = scorer.max_score(p, j["description"] or "", j["title"])
    text = None
    if tailor._claude():
        import yaml
        data = tailor._ask_json(f"""Write a cover letter for this job. HARD RULES:
- Use ONLY facts in the PROFILE. Never invent skills, numbers, employers or claims.
- 180-260 words, 3-4 short paragraphs, confident and specific, no clichés ("I am writing to express"), no fluff.
- Mirror the job description's wording for skills the profile genuinely has: {', '.join(sc['matched'][:12])}
- Do not claim these (profile lacks them): {', '.join(sc['missing'][:12]) or 'none'}
- Sign off with the candidate's name.
JOB: {j['title']} at {j['company']}
JOB DESCRIPTION:
{(j['description'] or '')[:8000]}
PROFILE:
{yaml.safe_dump({k: p.get(k) for k in ('name', 'headlines', 'summary_facts', 'experience', 'projects', 'skills', 'education')}, sort_keys=False)}
Return JSON: {{"letter": "..."}}""", 1500)
        if isinstance(data, dict) and data.get("letter"):
            cand = data["letter"].strip()
            allowed = scorer.profile_terms(p)
            if tailor.safe_text(cand, scorer.profile_text(p), allowed, scorer.profile_text(p)):
                text = cand
    text = text or _fallback_letter(p, j, pretty(p, sc["matched"]))
    fid = _letter_docx(user["id"], p, j, text)
    from . import pipeline
    pipeline.upsert(user["id"], job_id, cover_letter=text)
    return {"text": text, "docx": fid}


def _letter_docx(user_id: int, p: dict, j: dict, text: str) -> str:
    from docx import Document
    from docx.shared import Inches, Pt
    d = Document()
    for s in d.sections:
        s.top_margin = s.bottom_margin = s.left_margin = s.right_margin = Inches(0.9)
    st = d.styles["Normal"]
    st.font.name, st.font.size = "Arial", Pt(11)
    c = p.get("contact", {})
    hdr = d.add_paragraph()
    hdr.add_run(p.get("name", "")).bold = True
    contact = " | ".join(v for v in (c.get("email"), c.get("phone"), c.get("location")) if v)
    if contact:
        d.add_paragraph(contact)
    d.add_paragraph(datetime.now().strftime("%d %B %Y"))
    for para in text.split("\n\n"):
        d.add_paragraph(para.strip())
    who = re.sub(r"[^A-Za-z0-9]+", "_", p.get("name") or "Cover").strip("_")
    comp = re.sub(r"[^A-Za-z0-9]+", "_", j["company"] or "Company").strip("_")[:40]
    path = OUTPUT / f"u{user_id}" / f"{who}_Cover_Letter_{comp}.docx"
    path.parent.mkdir(parents=True, exist_ok=True)
    d.save(path)
    return db.save_file(user_id, path, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")


# ---------- interview prep ----------

def _fallback_prep(p: dict, j: dict, matched: list[str], missing: list[str]) -> list[dict]:
    qs = []
    for k in matched[:5]:
        qs.append({"q": f"Walk me through a project where you used {k}. What was hard, and what would you change?",
                   "type": "Technical", "tip": f"Pick one concrete story from your profile that uses {k}; state the result."})
    exp = (p.get("experience") or [{}])[0]
    for b in [b["text"] for b in exp.get("bullets", [])][:3]:
        qs.append({"q": f"You wrote: \"{b}\". Tell me more about that.", "type": "Your resume",
                   "tip": "Situation → what YOU did → measurable result. Be ready for 2 follow-up 'why' questions."})
    for k in missing[:3]:
        qs.append({"q": f"This role uses {k}. You haven't listed it. How would you get productive with it?",
                   "type": "Gap", "tip": f"Be honest; connect {k} to the closest tool you know, and give a 2-week ramp plan."})
    qs += [
        {"q": f"Why {j['company']}, and why this {j['title']} role?", "type": "Motivation",
         "tip": "Name one specific thing about the company plus one requirement that matches your strongest work."},
        {"q": "Tell me about a time you disagreed with a teammate or stakeholder.", "type": "Behavioral",
         "tip": "Show you listened, used data, and kept the relationship. End with the outcome."},
        {"q": "What questions do you have for us?", "type": "Closing",
         "tip": "Ask what success looks like in 90 days and what the team's biggest data problem is right now."},
    ]
    return qs


def interview_prep(user: dict, job_id: int) -> list[dict]:
    p = profiles.require_profile(user)
    j = _job(user, job_id)
    sc = scorer.max_score(p, j["description"] or "", j["title"])
    qs = None
    if tailor._claude():
        import yaml
        data = tailor._ask_json(f"""Prepare a candidate for an interview. Produce 10 likely questions for this job, mixing
technical (from the JD), questions about their resume, gap questions (skills the JD wants that the profile lacks: {', '.join(sc['missing'][:8]) or 'none'}),
and behavioral. For each give a short, specific tip that references the candidate's REAL experience from the profile (never invent experience).
JOB: {j['title']} at {j['company']}
JOB DESCRIPTION:
{(j['description'] or '')[:8000]}
PROFILE:
{yaml.safe_dump({k: p.get(k) for k in ('headlines', 'experience', 'projects', 'skills')}, sort_keys=False)}
Return JSON array: [{{"q": "...", "type": "Technical|Your resume|Gap|Behavioral|Motivation|Closing", "tip": "..."}}]""", 2500)
        if isinstance(data, list) and data and all(isinstance(x, dict) and x.get("q") for x in data):
            qs = [{"q": str(x["q"]), "type": str(x.get("type", "")), "tip": str(x.get("tip", ""))} for x in data[:12]]
    qs = qs or _fallback_prep(p, j, pretty(p, sc["matched"]), pretty(p, sc["missing"]))
    from . import pipeline
    pipeline.upsert(user["id"], job_id, interview_prep=json.dumps(qs))
    return qs


# ---------- stats + export ----------

def stats(user: dict) -> dict:
    from . import pipeline
    jobs = pipeline.list_jobs(user)
    by = {}
    for j in jobs:
        by[j["status"]] = by.get(j["status"], 0) + 1
    target = 85
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    uj = db.rows("SELECT status, follow_up, applied_at FROM user_jobs WHERE user_id=?", (user["id"],))
    applied_total = sum(1 for r in uj if r["status"] in ("applied", "interview", "offer", "rejected"))
    interviews = sum(1 for r in uj if r["status"] in ("interview", "offer"))
    followups = db.rows("""SELECT j.id, j.title, j.company, uj.follow_up FROM user_jobs uj JOIN jobs j ON j.id=uj.job_id
                           WHERE uj.user_id=? AND uj.follow_up IS NOT NULL AND uj.follow_up != '' AND uj.follow_up <= ?
                           AND uj.status NOT IN ('rejected','skipped','offer') ORDER BY uj.follow_up LIMIT 10""",
                        (user["id"], today))
    c = db.rows("SELECT status, step FROM contacts WHERE user_id=?", (user["id"],))
    emailed = sum(1 for r in c if (r["step"] or 0) > 0)
    replied = sum(1 for r in c if r["status"] == "replied")
    week = db.rows("""SELECT substr(sent_at,1,10) d, COUNT(*) n FROM sends WHERE user_id=? AND ok=1
                      GROUP BY substr(sent_at,1,10) ORDER BY d DESC LIMIT 7""", (user["id"],))
    ready = [j for j in jobs if (j["max_score"] or 0) >= target and j["status"] in ("new", "tailored")]
    return {
        "jobs": len(jobs), "by_status": by, "ready": len(ready),
        "top_ready": [{k: j[k] for k in ("id", "title", "company", "max_score", "status")} for j in ready[:5]],
        "applied": applied_total, "interviews": interviews,
        "interview_rate": round(100 * interviews / applied_total, 1) if applied_total else 0,
        "emailed": emailed, "replied": replied, "reply_rate": round(100 * replied / emailed, 1) if emailed else 0,
        "contacts": len(c), "followups_due": followups, "sends_by_day": list(reversed(week)),
    }


def export_csv(user: dict) -> str:
    rows = db.rows("""SELECT j.company, j.title, j.location, j.url, j.ats, uj.max_score, uj.score, uj.status,
                             uj.applied_at, uj.follow_up, uj.notes
                      FROM user_jobs uj JOIN jobs j ON j.id=uj.job_id
                      WHERE uj.user_id=? AND uj.status != 'new' ORDER BY uj.updated_at DESC""", (user["id"],))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Company", "Role", "Location", "Link", "ATS", "Ceiling", "Score", "Status", "Applied", "Follow-up", "Notes"])
    for r in rows:
        w.writerow([r["company"], r["title"], r["location"], r["url"], r["ats"], r["max_score"], r["score"],
                    r["status"], r["applied_at"] or "", r["follow_up"] or "", (r["notes"] or "").replace("\n", " ")])
    return buf.getvalue()
