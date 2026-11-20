"""Crea usuarios iniciales y, opcionalmente, una vacante de demostración con CV de ejemplo.

Uso:
  python -m scripts.seed            # crea admin, reclutador y jefe con contraseñas aleatorias
  python -m scripts.seed --demo     # además carga una vacante y 6 CV ficticios
"""
import secrets
import sys
from pathlib import Path

from app.auth import hash_password
from app.db import get_db, get_or_create_company, init_db
from app.parsing import extract_text
from app.skills.redact import redact


def make_user(db, email, name, role, password=None, company_id=None):
    password = password or secrets.token_urlsafe(9)
    db.execute("INSERT OR IGNORE INTO users(email,name,role,pw_hash,company_id) VALUES(?,?,?,?,?)",
               (email, name, role, hash_password(password), company_id))
    return password


def main():
    init_db()
    demo = "--demo" in sys.argv
    with get_db() as db:
        creds = []
        empresa = get_or_create_company(db, "Empresa de práctica")
        for email, name, role, password in [
            ("admin@localmatch.local", "Equipo de investigación", "admin", None),
            ("reclutadora@localmatch.local", "Rosa Reclutadora", "reclutador", None),
            ("jefe@localmatch.local", "Julio Jefe de Área", "jefe", None),
            ("postulante@demo.com", "Postulante Demo", "postulante", "demo12345"),
        ]:
            if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                continue
            cid = None if role == 'admin' else (empresa if role != 'postulante' else None)
            creds.append((email, make_user(db, email, name, role, password=password, company_id=cid), role))
        if demo:
            owner = db.execute("SELECT id FROM users WHERE email='reclutadora@localmatch.local'").fetchone()
            boss = db.execute("SELECT id FROM users WHERE email='jefe@localmatch.local'").fetchone()
            if owner and boss and not db.execute("SELECT 1 FROM vacancies").fetchone():
                vid = db.insert(
                    "INSERT INTO vacancies(title,area,description,must,nice,min_years,owner_id,boss_id,company_id,published) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("Analista de datos junior", "Operaciones",
                     "Analizar datos de ventas y logística, construir reportes y tableros para la gerencia.",
                     "SQL, Excel, Power BI", "Python, ERP, inglés", 1, owner["id"], boss["id"], empresa, 1))
                for f in sorted(Path("samples").glob("*.txt")):
                    data = f.read_bytes()
                    text = extract_text(f.name, data)
                    db.execute("INSERT INTO candidates(vacancy_id,filename,redacted_text,original_file,original_mime) VALUES(?,?,?,?,?)",
                               (vid, f.name, redact(text), data, "text/plain"))
    if creds:
        print("\nUsuarios creados (guarda estas contraseñas, no se vuelven a mostrar):")
        for e, p, r in creds:
            print(f"  {r:<11} {e:<32} {p}")
    else:
        print("Los usuarios iniciales ya existían.")


if __name__ == "__main__":
    main()
