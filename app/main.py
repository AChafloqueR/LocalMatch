import csv
import io
import json
import os
import re
import secrets

from dotenv import load_dotenv
load_dotenv()

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import llm
from .auth import NeedLogin, current_user, hash_password, require, verify_password
from . import catalog, features, public, ranking, reqs, scenario
from .web import go, own_candidate as _own_candidate, own_vacancy as _own_vacancy, page, templates
from .db import audit, get_db, init_db
from .parsing import extract_text
from .skills.pipeline import run_agent, vacancy_dict
from .skills.redact import redact
BASE = os.path.dirname(__file__)
app = FastAPI(title="LocalMatch")
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SECRET_KEY", "dev-only-change-me"),
    same_site="lax",
    https_only=os.getenv("HTTPS_ONLY", "0") == "1",
)
app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")

PROFILE = {"reclutador": "Personal de reclutamiento", "jefe": "Jefes de área"}
MAX_FILES, MAX_BYTES = 40, 5_000_000


def task_state(user) -> dict:
    """Tarea del estudio por perfil (RF-24): pasos y si ya se completó."""
    with get_db() as db:
        if user["role"] == "reclutador":
            vac = db.execute("SELECT COUNT(*) AS n FROM vacancies WHERE owner_id=?", (user["id"],)).fetchone()["n"]
            cand = db.execute("SELECT COUNT(*) AS n FROM candidates c JOIN vacancies v ON v.id=c.vacancy_id WHERE v.owner_id=?", (user["id"],)).fetchone()["n"]
            ran = db.execute("SELECT COUNT(*) AS n FROM candidates c JOIN vacancies v ON v.id=c.vacancy_id WHERE v.owner_id=? AND c.score IS NOT NULL", (user["id"],)).fetchone()["n"]
            sent = db.execute("SELECT COUNT(*) AS n FROM candidates c JOIN vacancies v ON v.id=c.vacancy_id WHERE v.owner_id=? AND c.shortlisted=1", (user["id"],)).fetchone()["n"]
            steps = [("Descargar los CV de práctica y crear una vacante", vac > 0), ("Cargar los CV en la vacante", cand > 0),
                     ("Ejecutar el agente (Preseleccionar y ordenar)", ran > 0), ("Enviar al jefe de área al menos un candidato", sent > 0)]
        elif user["role"] == "jefe":
            short = db.execute("SELECT COUNT(*) AS n FROM candidates c JOIN vacancies v ON v.id=c.vacancy_id WHERE v.boss_id=? AND c.shortlisted=1", (user["id"],)).fetchone()["n"]
            dec = db.execute("SELECT COUNT(*) AS n FROM candidates c JOIN vacancies v ON v.id=c.vacancy_id WHERE v.boss_id=? AND c.shortlisted=1 AND c.decision IS NOT NULL", (user["id"],)).fetchone()["n"]
            steps = [("Abrir la vacante asignada y revisar la lista corta", short > 0), ("Registrar tu decisión en al menos un candidato", dec > 0)]
        else:
            return {"steps": [], "done": True}
    return {"steps": steps, "done": all(d for _, d in steps)}


def sus_unlocked(user) -> bool:
    return os.getenv("SUS_REQUIRE_TASK", "1") != "1" or task_state(user)["done"]


def bootstrap_admin():
    """Crea el usuario de investigación desde ADMIN_EMAIL / ADMIN_PASSWORD (útil en servidores sin consola)."""
    email, pw = os.getenv("ADMIN_EMAIL", "").strip().lower(), os.getenv("ADMIN_PASSWORD", "")
    if not email or not pw:
        return
    with get_db() as db:
        if not db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            db.execute("INSERT INTO users(email,name,role,pw_hash) VALUES(?,?,?,?)",
                       (email, "Equipo de investigación", "admin", hash_password(pw)))


init_db()
bootstrap_admin()


@app.exception_handler(NeedLogin)
async def _need_login(request: Request, exc: NeedLogin):
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    return templates.TemplateResponse(
        request, "error.html", {"user": current_user(request), "flash": None, "provider": llm.provider(),
                                "code": exc.status_code, "detail": exc.detail}, status_code=exc.status_code)


@app.get("/health")
def health():
    return {"ok": True, "llm": llm.provider()}


# ---------- páginas legales (públicas) ----------
@app.get("/terminos")
def terminos(request: Request):
    return page(request, "terminos.html")


@app.get("/privacidad")
def privacidad(request: Request):
    return page(request, "privacidad.html")


# ---------- acceso ----------
@app.get("/")
def home(request: Request):
    return go(request, "/dashboard" if current_user(request) else "/empleos")


@app.get("/login")
def login_form(request: Request):
    return page(request, "login.html", error=None)


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...)):
    with get_db() as db:
        u = db.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
    if not u or not verify_password(password, u["pw_hash"]):
        return page(request, "login.html", error="Correo o contraseña incorrectos.")
    request.session["uid"] = u["id"]
    return go(request, "/dashboard")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return go(request, "/login")


# ---------- SUS ----------
from .sus import ITEMS, sus_score, category


@app.get("/sus")
def sus_form(request: Request, user=Depends(require("reclutador", "jefe"))):
    if not sus_unlocked(user):
        return go(request, "/dashboard", "Primero completa tu tarea del estudio para habilitar el cuestionario.")
    with get_db() as db:
        if db.execute("SELECT 1 FROM sus_responses WHERE user_id=?", (user["id"],)).fetchone():
            return go(request, "/dashboard", "Ya respondiste el cuestionario.")
    return page(request, "sus.html", items=ITEMS)


@app.post("/sus")
async def sus_submit(request: Request, user=Depends(require("reclutador", "jefe"))):
    if not sus_unlocked(user):
        return go(request, "/dashboard", "Primero completa tu tarea del estudio para habilitar el cuestionario.")
    form = await request.form()
    if not form.get("consent"):
        return go(request, "/sus", "Debes aceptar el uso de tus respuestas para el estudio.")
    try:
        answers = [int(form.get(f"q{i}", 0)) for i in range(1, 11)]
        if any(a not in (1, 2, 3, 4, 5) for a in answers):
            raise ValueError
    except (ValueError, TypeError):
        return go(request, "/sus", "Responde todas las preguntas con valores entre 1 y 5.")
    score = sus_score(answers)
    cat = category(score)
    with get_db() as db:
        db.execute("""INSERT INTO sus_responses(user_id,role,score,category,answers_json,profile,answers)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(user_id) DO UPDATE SET role=excluded.role, score=excluded.score,
                       category=excluded.category, answers_json=excluded.answers_json, profile=excluded.profile, answers=excluded.answers""",
                   (user["id"], user["role"], score, cat, json.dumps(answers, ensure_ascii=False), user["role"], json.dumps(answers, ensure_ascii=False)))
        audit(db, user["id"], "sus_respondido", "usuario", user["id"], f"score={score:.1f} cat={cat}")
    return go(request, "/dashboard", f"Gracias! Tu puntaje SUS: {score:.1f} ({cat}).")


@app.get("/dashboard")
def dashboard(request: Request, user=Depends(require())):
    if user["role"] == "postulante":
        return go(request, "/empleos")
    metrics = None
    with get_db() as db:
        ranking.close_expired(db)
        if user["role"] == "reclutador":
            metrics = ranking.company_metrics(db, user["company_id"])
            rows = db.execute(
                "SELECT v.*, (SELECT COUNT(*) FROM candidates c WHERE c.vacancy_id=v.id) AS n,"
                " (SELECT COUNT(*) FROM candidates c WHERE c.vacancy_id=v.id AND c.shortlisted=1) AS short"
                " FROM vacancies v WHERE v.company_id=? ORDER BY v.id DESC", (user["company_id"],)).fetchall()
        elif user["role"] == "jefe":
            rows = db.execute(
                "SELECT v.*, (SELECT COUNT(*) FROM candidates c WHERE c.vacancy_id=v.id AND c.shortlisted=1) AS short,"
                " (SELECT COUNT(*) FROM candidates c WHERE c.vacancy_id=v.id AND c.shortlisted=1 AND c.decision IS NOT NULL) AS decided"
                " FROM vacancies v WHERE boss_id=? ORDER BY v.id DESC", (user["id"],)).fetchall()
        else:
            rows = []
        groups = []
        if user["role"] == "jefe":
            for r in rows:
                cs = db.execute("SELECT * FROM candidates WHERE vacancy_id=? AND shortlisted=1", (r["id"],)).fetchall()
                if cs:
                    vd = vacancy_dict(r)
                    groups.append({"v": vd, "cands": ranking.decorate(cs, vd)})
        sus = db.execute("SELECT 1 FROM sus_responses WHERE user_id=?", (user["id"],)).fetchone()
    task = task_state(user) if user["role"] in ("reclutador", "jefe") else None
    companies = _companies() if user["role"] == "admin" else []
    return page(request, "dashboard.html", rows=rows, sus_done=bool(sus), task=task, metrics=metrics, groups=groups, companies=companies)


# ---------- reclutador: vacantes ----------
def _form_values(v=None, t=None):
    # Default scoring config
    default_weights = {"must": 0.50, "nice": 0.15, "exp": 0.20, "sem": 0.15}
    default_exp_curve = "lineal"
    default_penalties = []
    default_bonuses = []
    
    if v is not None:
        items, qs = reqs.items_from_row(v), reqs.questions_from_row(v)
        weights = {}
        if v["weights_json"]:
            try:
                weights = json.loads(v["weights_json"])
            except (json.JSONDecodeError, TypeError):
                weights = default_weights
        else:
            weights = default_weights
        penalties = v["penalties_json"] or json.dumps(default_penalties)
        bonuses = v["bonuses_json"] or json.dumps(default_bonuses)
        return {"title": v["title"], "area": v["area"], "description": v["description"], "min_years": v["min_years"], "boss_id": v["boss_id"],
                "published": bool(v["published"]), "closing_date": v["closing_date"] or "", "top_n": v["top_n"] or 5,
                "rows": reqs.pad_rows(items), "qrows": reqs.pad_questions(qs),
                "weights": weights, "exp_curve": v["exp_curve"] or default_exp_curve,
                "penalties_json": penalties, "bonuses_json": bonuses,
                "custom_instructions": v["custom_instructions"] or ""}
    if t is not None:
        qs = [{"text": q, "mandatory": m} for q, m in t["questions"]]
        return {"title": t["title"], "area": t["area"], "description": t["description"], "min_years": t["min_years"], "boss_id": None,
                "published": True, "closing_date": "", "top_n": 5, "rows": reqs.pad_rows(t["items"]), "qrows": reqs.pad_questions(qs),
                "weights": default_weights, "exp_curve": default_exp_curve,
                "penalties_json": json.dumps(default_penalties), "bonuses_json": json.dumps(default_bonuses),
                "custom_instructions": ""}
    return {"title": "", "area": "", "description": "", "min_years": 1, "boss_id": None, "published": True, "closing_date": "", "top_n": 5,
            "rows": reqs.pad_rows([]), "qrows": reqs.pad_questions([]),
            "weights": default_weights, "exp_curve": default_exp_curve,
            "penalties_json": json.dumps(default_penalties), "bonuses_json": json.dumps(default_bonuses),
            "custom_instructions": ""}


def _vacancy_fields(form) -> dict:
    title, area = " ".join(str(form.get("title", "")).split())[:100], " ".join(str(form.get("area", "")).split())[:80]
    description = str(form.get("description", "")).strip()[:3000]
    if not title or not area or not description:
        raise HTTPException(400, "Completa el puesto, el área y la descripción.")
    try:
        boss_id = int(form.get("boss_id", ""))
        min_years = max(float(form.get("min_years", 0) or 0), 0)
        top_n = min(max(int(form.get("top_n", 5) or 5), 3), 10)
    except ValueError:
        raise HTTPException(400, "Revisa los números del formulario.")
    closing = str(form.get("closing_date", "")).strip()
    if closing and not re.match(r"^\d{4}-\d{2}-\d{2}$", closing):
        raise HTTPException(400, "La fecha límite no es válida.")
    items = reqs.items_from_form(form)
    must, nice = reqs.legacy_lists(items)
    
    # Scoring config
    weights = {}
    for k in ("must", "nice", "exp", "sem"):
        v = form.get(f"w_{k}")
        if v:
            try:
                weights[k] = max(0, min(100, int(v))) / 100
            except ValueError:
                pass
    # Validar suma ~100%
    if weights and abs(sum(weights.values()) - 1.0) > 0.01:
        raise HTTPException(400, "Los pesos deben sumar 100%.")
    weights_json = json.dumps(weights) if weights else None
    
    exp_curve = form.get("exp_curve", "lineal")
    if exp_curve not in ("lineal", "sqrt", "log", "step"):
        exp_curve = "lineal"
    
    penalties_json = form.get("penalties_json")
    if penalties_json:
        try:
            json.loads(penalties_json)  # validar JSON
        except json.JSONDecodeError:
            raise HTTPException(400, "penalties_json no es JSON válido.")
    
    bonuses_json = form.get("bonuses_json")
    if bonuses_json:
        try:
            json.loads(bonuses_json)  # validar JSON
        except json.JSONDecodeError:
            raise HTTPException(400, "bonuses_json no es JSON válido.")
    
    custom_instructions = form.get("custom_instructions", "").strip()
    if len(custom_instructions) > 2000:
        raise HTTPException(400, "Instrucciones personalizadas muy largas (máx 2000 caracteres).")
    
    return {"title": title, "area": area, "description": description, "boss_id": boss_id, "min_years": min_years, "top_n": top_n,
            "closing": closing or None, "published": 1 if form.get("published") else 0, "items": items, "must": must, "nice": nice,
            "questions": reqs.questions_from_form(form),
            "weights_json": weights_json, "exp_curve": exp_curve,
            "penalties_json": penalties_json, "bonuses_json": bonuses_json,
            "custom_instructions": custom_instructions}


def _bosses(db, user):
    return db.execute("SELECT id,name FROM users WHERE role='jefe' AND company_id=? ORDER BY name", (user["company_id"],)).fetchall()


@app.get("/vacancies/new")
def vacancy_new(request: Request, plantilla: str = "", user=Depends(require("reclutador"))):
    with get_db() as db:
        bosses = _bosses(db, user)
    f = _form_values(t=catalog.template(plantilla))
    return page(request, "vacancy_new.html", bosses=bosses, f=f, plantillas=catalog.TEMPLATES, kinds=catalog.KINDS, plantilla=plantilla)


@app.post("/vacancies/new")
async def vacancy_create(request: Request, user=Depends(require("reclutador"))):
    d = _vacancy_fields(await request.form())
    with get_db() as db:
        _check_boss(db, d["boss_id"], user)
        vid = db.insert(
            "INSERT INTO vacancies(title,area,description,must,nice,min_years,owner_id,boss_id,company_id,published,requirements_json,questions_json,closing_date,top_n,weights_json,exp_curve,penalties_json,bonuses_json,scoring_version,custom_instructions)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,2,?)",
            (d["title"], d["area"], d["description"], d["must"], d["nice"], d["min_years"], user["id"], d["boss_id"], user["company_id"], d["published"],
             json.dumps(d["items"], ensure_ascii=False), json.dumps(d["questions"], ensure_ascii=False), d["closing"], d["top_n"],
             d["weights_json"], d["exp_curve"], d["penalties_json"], d["bonuses_json"], d["custom_instructions"]))
        audit(db, user["id"], "vacante_creada", "vacante", vid, d["title"])
    return go(request, f"/vacancies/{vid}", "Convocatoria creada." + (" Ya aparece en el portal de empleos." if d["published"] else " Ahora sube los CV."))


@app.get("/vacancies/{vid}/edit")
def vacancy_edit_form(request: Request, vid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        v = _own_vacancy(db, vid, user)
        bosses = _bosses(db, user)
    return page(request, "vacancy_edit.html", v=v, bosses=bosses, f=_form_values(v=v), kinds=catalog.KINDS)


@app.post("/vacancies/{vid}/edit")
async def vacancy_edit(request: Request, vid: int, user=Depends(require("reclutador"))):
    d = _vacancy_fields(await request.form())
    with get_db() as db:
        _own_vacancy(db, vid, user)
        _check_boss(db, d["boss_id"], user)
        db.execute("UPDATE vacancies SET title=?,area=?,description=?,must=?,nice=?,min_years=?,boss_id=?,published=?,requirements_json=?,questions_json=?,closing_date=?,top_n=?,weights_json=?,exp_curve=?,penalties_json=?,bonuses_json=?,custom_instructions=? WHERE id=?",
                   (d["title"], d["area"], d["description"], d["must"], d["nice"], d["min_years"], d["boss_id"], d["published"],
                    json.dumps(d["items"], ensure_ascii=False), json.dumps(d["questions"], ensure_ascii=False), d["closing"], d["top_n"],
                    d["weights_json"], d["exp_curve"], d["penalties_json"], d["bonuses_json"], d["custom_instructions"], vid))
        audit(db, user["id"], "vacante_editada", "vacante", vid, d["title"])
    return go(request, f"/vacancies/{vid}", "Convocatoria actualizada. Vuelve a ejecutar el agente para recalcular el ranking.")


@app.post("/vacancies/{vid}/toggle-status")
def vacancy_toggle(request: Request, vid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        v = _own_vacancy(db, vid, user)
        new = "abierta" if v["status"] == "cerrada" else "cerrada"
        db.execute("UPDATE vacancies SET status=? WHERE id=?", (new, vid))
        if new == "cerrada":
            ranking.purge_originals(db, vid)
        audit(db, user["id"], "vacante_" + ("cerrada" if new == "cerrada" else "reabierta"), "vacante", vid)
    return go(request, f"/vacancies/{vid}", "Vacante cerrada." if new == "cerrada" else "Vacante reabierta.")


@app.get("/vacancies/{vid}/ranking.csv")
def ranking_csv(vid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        v = _own_vacancy(db, vid, user)
        rows = db.execute("SELECT * FROM candidates WHERE vacancy_id=? ORDER BY score IS NULL, score DESC, id", (vid,)).fetchall()
        audit(db, user["id"], "ranking_exportado", "vacante", vid, f"{len(rows)} filas")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["posicion", "candidato", "origen", "nombre", "correo", "telefono", "archivo", "puntaje", "requisitos_obligatorios_cumplidos", "faltantes", "anios_experiencia", "formacion", "enviado_al_jefe", "decision_del_jefe"])
    for i, c in enumerate(rows, 1):
        prof = json.loads(c["profile_json"]) if c["profile_json"] else {}
        sc = json.loads(c["breakdown_json"]) if c["breakdown_json"] else {}
        w.writerow([i, f"#{c['id']}", c["source"], c["applicant_name"] or "", c["applicant_email"] or "", c["applicant_phone"] or "", c["filename"], c["score"], ";".join(prof.get("must_found", [])), ";".join(sc.get("must_missing", [])),
                    prof.get("years", ""), prof.get("education", ""), "sí" if c["shortlisted"] else "no", c["decision"] or ""])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=ranking_vacante_{vid}.csv", "Cache-Control": "no-store"})


@app.get("/task/cvs.zip")
def task_cvs(user=Depends(require("reclutador"))):
    return Response(scenario.cvs_zip(), media_type="application/zip",
                    headers={"Content-Disposition": "attachment; filename=CV_de_practica.zip"})


def _check_boss(db, boss_id: int, user):
    ok = db.execute("SELECT 1 FROM users WHERE id=? AND role='jefe' AND company_id=?", (boss_id, user["company_id"])).fetchone()
    if not ok:
        raise HTTPException(400, "El jefe de área debe pertenecer a tu empresa.")


@app.get("/vacancies/{vid}")
def vacancy_detail(request: Request, vid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        v = _own_vacancy(db, vid, user)
        cands = db.execute("SELECT * FROM candidates WHERE vacancy_id=?", (vid,)).fetchall()
        boss = db.execute("SELECT name,email FROM users WHERE id=?", (v["boss_id"],)).fetchone()
    vd = vacancy_dict(v)
    rows = ranking.decorate(cands, vd)
    return page(request, "vacancy_detail.html", v=vd, cands=rows, boss=boss, n_top=sum(1 for r in rows if r["in_top"]), n_sel=sum(1 for r in rows if r["shortlisted"]))


@app.post("/vacancies/{vid}/select-top")
def select_top(request: Request, vid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        v = _own_vacancy(db, vid, user)
        # Marcar los top N candidatos (según score) como shortlisted para enviarlos al jefe
        candidates = db.execute("SELECT * FROM candidates WHERE vacancy_id=? ORDER BY score IS NULL, score DESC", (vid,)).fetchall()
        top_n = min(v["top_n"], len(candidates))
        for i, c in enumerate(candidates):
            if i < top_n:
                db.execute("UPDATE candidates SET shortlisted=? WHERE id=?", (1 if i < top_n else 0, c["id"]))
        audit(db, user["id"], "candidatos_seleccionados", "vacante", vid, f"{top_n} candidatos seleccionados para enviar al jefe")
    return go(request, f"/vacancies/{vid}", f"{top_n} candidatos seleccionados y enviados al jefe de área.")


@app.post("/vacancies/{vid}/upload")
async def upload(request: Request, vid: int, files: list[UploadFile] = File(...), consent: str = Form(""),
                 user=Depends(require("reclutador"))):
    if not consent:
        return go(request, f"/vacancies/{vid}", "Debes declarar que los CV son sintéticos o que cuentas con el consentimiento de sus titulares.")
    with get_db() as db:
        v = _own_vacancy(db, vid, user)
        if v["status"] == "cerrada":
            return go(request, f"/vacancies/{vid}", "La vacante está cerrada. Reábrela para cargar CV.")
        ok = bad = 0
        for f in files[:MAX_FILES]:
            data = await f.read()
            try:
                if not f.filename or len(data) > MAX_BYTES or not f.filename.lower().endswith((".pdf", ".docx", ".txt")):
                    raise ValueError
                text = extract_text(f.filename, data).replace("\x00", "")
                if len(text.strip()) < 30:
                    raise ValueError
            except Exception:
                bad += 1
                continue
            # Guardar el texto SIN redaction de inmediato; se anonimizará cuando el agente se ejecute
            import hashlib
            cv_hash = hashlib.sha256(data).hexdigest()
            db.execute("INSERT INTO candidates(vacancy_id,filename,redacted_text,original_file,original_mime,applicant_name,source,cv_hash) VALUES(?,?,?,?,?,?,'reclutamiento',?)",
                       (vid, f.filename, text, data, f.content_type, os.path.splitext(f.filename)[0][:80], cv_hash))
            ok += 1
        audit(db, user["id"], "cv_cargados", "vacante", vid, f"{ok} CV cargado(s).")
    msg = f"{ok} CV cargado(s)." + (f" {bad} no se pudieron leer." if bad else "")
    return go(request, f"/vacancies/{vid}", msg)


@app.post("/vacancies/{vid}/run")
def run(request: Request, vid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        v = _own_vacancy(db, vid, user)
        if v["status"] == "cerrada":
            return go(request, f"/vacancies/{vid}", "La vacante está cerrada. Reábrela para ejecutar el agente.")
    result = run_agent(vid)
    n = result["n_processed"]
    with get_db() as db:
        audit(db, user["id"], "agente_ejecutado", "vacante", vid, f"{n} candidatos evaluados")
    return go(request, f"/vacancies/{vid}", f"El agente evaluó {n} candidato(s). (cache: {result['used_cache']}, {result['elapsed_seconds']}s)")


@app.post("/vacancies/{vid}/delete-cvs")
def delete_cvs(request: Request, vid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        _own_vacancy(db, vid, user)
        db.execute("DELETE FROM candidates WHERE vacancy_id=?", (vid,))
        audit(db, user["id"], "cv_eliminados_todos", "vacante", vid)
    return go(request, f"/vacancies/{vid}", "Todos los CV de la vacante fueron eliminados.")


@app.post("/candidates/{cid}/shortlist")
def shortlist(request: Request, cid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        c = _own_candidate(db, cid, user)
        db.execute("UPDATE candidates SET shortlisted=? WHERE id=?", (0 if c["shortlisted"] else 1, cid))
        audit(db, user["id"], "candidato_retirado" if c["shortlisted"] else "candidato_enviado", "candidato", cid)
        boss = db.execute("SELECT u.name, u.email FROM users u JOIN vacancies v ON v.boss_id=u.id WHERE v.id=?", (c["vacancy_id"],)).fetchone()
    who = f"{boss['name']} ({boss['email']})" if boss else "el jefe de área"
    msg = f"Quitaste al candidato de la lista de {who}." if c["shortlisted"] else f"Candidato enviado a {who}. Lo verá al ingresar con su cuenta."
    return go(request, f"/vacancies/{c['vacancy_id']}", msg)


@app.post("/candidates/{cid}/note")
def note(request: Request, cid: int, human_note: str = Form(""), user=Depends(require("reclutador"))):
    with get_db() as db:
        c = _own_candidate(db, cid, user)
        db.execute("UPDATE candidates SET human_note=? WHERE id=?", (human_note.strip()[:500], cid))
        audit(db, user["id"], "nota_manual", "candidato", cid)
    return go(request, f"/vacancies/{c['vacancy_id']}", "Nota guardada.")


@app.post("/candidates/{cid}/delete")
def delete_candidate(request: Request, cid: int, user=Depends(require("reclutador"))):
    with get_db() as db:
        c = _own_candidate(db, cid, user)
        db.execute("DELETE FROM candidates WHERE id=?", (cid,))
        audit(db, user["id"], "cv_eliminado", "candidato", cid)
    return go(request, f"/vacancies/{c['vacancy_id']}", "CV eliminado.")


@app.get("/candidates/{cid}/original")
def candidate_original(cid: int, user=Depends(require("reclutador", "jefe"))):
    with get_db() as db:
        if user["role"] == "reclutador":
            c = _own_candidate(db, cid, user)
        else:
            c = db.execute("SELECT c.* FROM candidates c JOIN vacancies v ON v.id=c.vacancy_id WHERE c.id=? AND c.shortlisted=1 AND v.boss_id=?",
                           (cid, user["id"])).fetchone()
            if not c:
                raise HTTPException(404, "Candidato no encontrado.")
        if c["original_file"] is None:
            raise HTTPException(404, "No hay archivo original disponible.")
        return Response(c["original_file"], media_type=c["original_mime"] or "application/octet-stream",
                        headers={"Content-Disposition": f"attachment; filename={c['filename']}"})


# ---------- jefe de área ----------
@app.get("/shortlists/{vid}")
def shortlist_view(request: Request, vid: int, user=Depends(require("jefe"))):
    with get_db() as db:
        v = db.execute("SELECT * FROM vacancies WHERE id=? AND boss_id=?", (vid, user["id"])).fetchone()
        if not v:
            raise HTTPException(404, "Vacante no encontrada.")
        cands = db.execute("SELECT * FROM candidates WHERE vacancy_id=? AND shortlisted=1", (vid,)).fetchall()
    vd = vacancy_dict(v)
    return page(request, "shortlist.html", v=vd, cands=ranking.decorate(cands, vd))


@app.post("/candidates/{cid}/decision")
def decision(request: Request, cid: int, decision: str = Form(...), decision_note: str = Form(""),
             user=Depends(require("jefe"))):
    if decision not in ("Entrevistar", "En espera", "Descartar"):
        raise HTTPException(400, "Decisión no válida.")
    with get_db() as db:
        c = db.execute("SELECT c.vacancy_id FROM candidates c JOIN vacancies v ON v.id=c.vacancy_id "
                       "WHERE c.id=? AND v.boss_id=? AND c.shortlisted=1", (cid, user["id"])).fetchone()
        if not c:
            raise HTTPException(404, "Candidato no encontrado.")
        db.execute("UPDATE candidates SET decision=?, decision_note=? WHERE id=?",
                   (decision, decision_note.strip()[:500], cid))
        audit(db, user["id"], "decision_jefe", "candidato", cid, decision)
    return go(request, "/dashboard", "Decisión registrada.")


# ---------- administración de cuentas (sin necesidad de consola) ----------
def _user_counts():
    with get_db() as db:
        rows = db.execute("SELECT role, COUNT(*) AS n FROM users WHERE email NOT LIKE ? GROUP BY role", (scenario.OWNER_PATTERN,)).fetchall()
    return {r["role"]: r["n"] for r in rows}


def _companies():
    with get_db() as db:
        return db.execute(
            "SELECT c.id, c.name,"
            " (SELECT COUNT(*) FROM users u WHERE u.company_id=c.id AND u.role='reclutador' AND u.email NOT LIKE ?) AS rec,"
            " (SELECT COUNT(*) FROM users u WHERE u.company_id=c.id AND u.role='jefe') AS jef,"
            " (SELECT COUNT(*) FROM vacancies v WHERE v.company_id=c.id) AS vac,"
            " (SELECT COUNT(*) FROM candidates x JOIN vacancies v ON v.id=x.vacancy_id WHERE v.company_id=c.id) AS post"
            " FROM companies c ORDER BY c.name", (scenario.OWNER_PATTERN,)).fetchall()


def _admin_page(request, created=None):
    return page(request, "admin_users.html", counts=_user_counts(), companies=_companies(), created=created)


@app.get("/admin/users")
def admin_users(request: Request, user=Depends(require("admin"))):
    return _admin_page(request)


@app.post("/admin/companies")
def admin_company(request: Request, name: str = Form(...), user=Depends(require("admin"))):
    name = " ".join(name.split())[:80]
    if len(name) < 2:
        raise HTTPException(400, "Escribe el nombre de la empresa.")
    with get_db() as db:
        if db.execute("SELECT 1 FROM companies WHERE name=?", (name,)).fetchone():
            return go(request, "/admin/users", "Esa empresa ya existe.")
        cid = db.insert("INSERT INTO companies(name) VALUES(?)", (name,))
        audit(db, user["id"], "empresa_creada", "empresa", cid, name)
    return go(request, "/admin/users", "Empresa creada. Ahora crea sus cuentas de reclutamiento y jefes de área.")


def _company_or_400(db, role: str, company_id: int | None):
    if role == "admin":
        return None
    if not company_id or not db.execute("SELECT 1 FROM companies WHERE id=?", (company_id,)).fetchone():
        raise HTTPException(400, "Elige la empresa de la cuenta.")
    return company_id


@app.post("/admin/users/one")
def admin_user_one(request: Request, email: str = Form(...), name: str = Form(...), role: str = Form(...),
                   company_id: int | None = Form(None), user=Depends(require("admin"))):
    email = email.strip().lower()
    if role not in ("reclutador", "jefe", "admin") or "@" not in email:
        raise HTTPException(400, "Datos no válidos.")
    pw = secrets.token_urlsafe(9)
    with get_db() as db:
        cid = _company_or_400(db, role, company_id)
        if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            return go(request, "/admin/users", "Ese correo ya existe.")
        db.execute("INSERT INTO users(email,name,role,pw_hash,company_id) VALUES(?,?,?,?,?)",
                   (email, name.strip()[:80], role, hash_password(pw), cid))
        audit(db, user["id"], "cuenta_creada", "usuario", None, f"{role} · {email}")
    return _admin_page(request, created=(email, pw))


@app.post("/admin/users/bulk")
def admin_users_bulk(role: str = Form(...), count: int = Form(...), company_id: int | None = Form(None), user=Depends(require("admin"))):
    if role not in PROFILE or not 1 <= count <= 100:
        raise HTTPException(400, "Datos no válidos.")
    prefix = "rec" if role == "reclutador" else "jef"
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["correo", "contrasena", "rol", "empresa_id"])
    with get_db() as db:
        cid = _company_or_400(db, role, company_id)
        for i in range(1, count + 1):
            email = f"{prefix}{i:02d}-e{cid}@localmatch.local"
            if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                continue
            pw = secrets.token_urlsafe(8)
            db.execute("INSERT INTO users(email,name,role,pw_hash,company_id) VALUES(?,?,?,?,?)",
                       (email, f"Participante {prefix.upper()}{i:02d} (E{cid})", role, hash_password(pw), cid))
            w.writerow([email, pw, role, cid])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=credenciales_{role}_empresa{cid}.csv",
                             "Cache-Control": "no-store"})


@app.post("/admin/scenario")
def admin_scenario(request: Request, user=Depends(require("admin"))):
    res = scenario.prepare_for_jefes(user["id"])
    msg = (f"Escenario preparado para {res['creadas']} jefe(s) de área: {res['cv_por_vacante']} CV de práctica y una lista corta de {res['lista_corta']}."
           if res["creadas"] else "Todos los jefes de área ya tienen su escenario.")
    if res.get("sin_empresa"):
        msg += f" {res['sin_empresa']} jefe(s) no tienen empresa asignada y se omitieron."
    return go(request, "/admin/users", msg)


@app.get("/admin/audit")
def admin_audit(request: Request, user=Depends(require("admin"))):
    with get_db() as db:
        rows = db.execute("SELECT a.*, u.email FROM audit_log a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 200").fetchall()
    return page(request, "admin_audit.html", rows=rows)


@app.get("/admin/sus")
def admin_sus(request: Request, user=Depends(require("admin"))):
    with get_db() as db:
        rows = db.execute("""
            SELECT sr.user_id, u.name, u.email, u.role, sr.score, sr.category, sr.answers_json, sr.created_at
            FROM sus_responses sr JOIN users u ON u.id=sr.user_id ORDER BY sr.id""").fetchall()
    from .sus import describe
    by_profile = {}
    for r in rows:
        key = "Personal de reclutamiento" if r["role"] == "reclutador" else "Jefes de área"
        if key not in by_profile:
            by_profile[key] = []
        by_profile[key].append(r["score"])
    stats = {p: describe(scores) for p, scores in by_profile.items()}
    # Asegurar que ambos perfiles existan
    for p in ("Personal de reclutamiento", "Jefes de área"):
        if p not in stats:
            stats[p] = describe([])
    return page(request, "admin_sus.html", stats=stats)


@app.get("/admin/sus.csv")
def admin_sus_csv(request: Request, user=Depends(require("admin"))):
    with get_db() as db:
        rows = db.execute("""
            SELECT sr.user_id, u.name, u.email, u.role, sr.score, sr.category, sr.answers_json, sr.created_at
            FROM sus_responses sr JOIN users u ON u.id=sr.user_id ORDER BY sr.id""").fetchall()
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "nombre", "correo", "perfil", "puntaje", "categoria", "respuestas", "fecha"])
    profile_map = {"reclutador": "Personal de reclutamiento", "jefe": "Jefes de área"}
    for i, r in enumerate(rows, 1):
        w.writerow([f"P{i:03d}", r["name"], r["email"], profile_map.get(r["role"], r["role"]), f"{r['score']:.1f}", r["category"], r["answers_json"], r["created_at"]])
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=sus_respuestas.csv", "Cache-Control": "no-store"})


@app.post("/admin/vacancies/{vid}/delete")
def admin_delete_vacancy(request: Request, vid: int, user=Depends(require("admin"))):
    with get_db() as db:
        # Verificar que la vacante existe y pertenece a esta admin's company
        v = db.execute("SELECT * FROM vacancies WHERE id=? AND company_id=(SELECT company_id FROM users WHERE id=?)", (vid, user["id"])).fetchone()
        if not v:
            raise HTTPException(404, "Vacante no encontrada o no tienes permiso.")
        # Eliminar todos los CVs y candidatos asociados
        db.execute("DELETE FROM candidates WHERE vacancy_id=?", (vid,))
        # Eliminar la vacante
        db.execute("DELETE FROM vacancies WHERE id=?", (vid,))
        audit(db, user["id"], "vacante_eliminada", "vacante", vid, f"Vacante '{v['title']}' eliminada por administrador")
    return go(request, "/admin/users", "Vacante eliminada exitosamente.")


app.include_router(public.router)


app.include_router(features.router)
