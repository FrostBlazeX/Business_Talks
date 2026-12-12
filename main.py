import os
import secrets
from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from fastapi import FastAPI, Request, Depends, status, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

from questions import QUESTIONS

app = FastAPI(title="Business Talks")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# Neon's Vercel integration sets DATABASE_URL (and a few POSTGRES_* variants).
DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set. Add your Neon connection string.")

# No fallback defaults: the admin area stays locked until these are set.
security = HTTPBasic()
ADMIN_USER = os.environ.get("ADMIN_USER")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")


def get_conn():
    # `with get_conn() as conn:` commits on success, rolls back on error, then closes.
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def require_admin(credentials: HTTPBasicCredentials = Depends(security)):
    if not ADMIN_USER or not ADMIN_PASSWORD:
        raise HTTPException(status_code=503, detail="Admin not configured")
    user_ok = secrets.compare_digest(credentials.username, ADMIN_USER)
    pass_ok = secrets.compare_digest(credentials.password, ADMIN_PASSWORD)
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin login required",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


def init_db():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS submissions (
                id         BIGSERIAL PRIMARY KEY,
                name       TEXT,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS answers (
                id            BIGSERIAL PRIMARY KEY,
                submission_id BIGINT,
                question_id   TEXT,
                value         TEXT
            )
        """)


init_db()


@app.get("/")
def survey(request: Request):
    sections = {}
    for i, q in enumerate(QUESTIONS, start=1):
        sections.setdefault(q["section"], []).append({**q, "number": i})
    return templates.TemplateResponse(
        request, "survey.html",
        {"sections": sections, "total": len(QUESTIONS)},
    )


@app.post("/submit")
async def submit(request: Request):
    form = await request.form()
    name = None

    answer_rows = []
    for q in QUESTIONS:
        if q["type"] == "multi":
            values = form.getlist(q["id"])  # every ticked box
        else:
            single = (form.get(q["id"]) or "").strip()
            values = [single] if single else []
        for value in values:
            answer_rows.append((q["id"], value))

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO submissions (name, created_at) VALUES (%s, %s) RETURNING id",
                (name, datetime.now().isoformat(timespec="seconds")),
            )
            submission_id = cur.fetchone()["id"]
            if answer_rows:
                cur.executemany(
                    "INSERT INTO answers (submission_id, question_id, value) VALUES (%s, %s, %s)",
                    [(submission_id, qid, val) for qid, val in answer_rows],
                )

    return RedirectResponse(url="/thanks", status_code=303)


@app.get("/results")
def results(request: Request, admin: str = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM submissions")
            total_submissions = cur.fetchone()["n"]

            # One query for everything, grouped by question in Python
            # (fewer round trips to the remote database).
            cur.execute(
                """
                SELECT a.question_id AS question_id, a.value AS value, s.name AS name
                FROM answers a
                JOIN submissions s ON s.id = a.submission_id
                ORDER BY a.id
                """
            )
            all_rows = cur.fetchall()

    rows_by_question = {}
    for row in all_rows:
        rows_by_question.setdefault(row["question_id"], []).append(row)

    sections = {}
    for i, q in enumerate(QUESTIONS, start=1):
        rows = rows_by_question.get(q["id"], [])

        if q["type"] in ("single", "multi"):
            counts = {}
            for row in rows:
                counts[row["value"]] = counts.get(row["value"], 0) + 1
            total_votes = sum(counts.values())
            tallies = []
            for option, count in sorted(counts.items(), key=lambda kv: kv[1], reverse=True):
                pct = round(100 * count / total_votes) if total_votes else 0
                tallies.append({"option": option, "count": count, "pct": pct})
            item = {"question": q, "number": i, "kind": "poll",
                    "tallies": tallies, "total_votes": total_votes}
        else:
            responses = [{"text": row["value"], "name": row["name"] or "Anonymous"}
                         for row in rows]
            item = {"question": q, "number": i,
                    "kind": "text", "responses": responses}

        sections.setdefault(q["section"], []).append(item)

    return templates.TemplateResponse(
        request, "results.html",
        {"sections": sections, "total_submissions": total_submissions},
    )


@app.post("/admin/reset")
def reset(admin: str = Depends(require_admin)):
    with get_conn() as conn:
        conn.execute("DELETE FROM answers")
        conn.execute("DELETE FROM submissions")
    return {"status": "cleared"}


@app.get("/thanks")
def thanks(request: Request):
    return templates.TemplateResponse(request, "thanks.html", {})