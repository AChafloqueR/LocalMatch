"""Skill 2 · Extraer perfil: competencias, experiencia y formación del CV."""
import datetime
import re

from .. import llm
from .textutil import has_term, norm

EDU = [
    ("doctorad", "Doctorado"), ("maestr", "Maestría"), ("ingenier", "Ingeniería"),
    ("licenciad", "Licenciatura"), ("bachiller", "Bachiller"), ("tecnic", "Técnico"),
    ("universit", "Universitario"),
]

CERT_PATTERNS = [
    r'\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3}\s+(?:Certified|Certification|Certificación)\b',
    r'\b(?:AWS|Azure|GCP|Google|Microsoft|Oracle|Cisco|VMware|Red\s+Hat|PMP|Scrum|ITIL|ISO|TOGAF|CISSP|CISA|CISM|CEH)\s+[A-Z][a-z]*(?:\s+[A-Z][a-z]+){0,2}\b',
]

LANG_PATTERNS = [
    r'\b(?:Inglés|Español|Francés|Portugués|Alemán|Italiano|Chino|Japonés|Coreano|Ruso)\s*[A-C]?[12]?\b',
]


def _extract_certifications(text: str) -> list[str]:
    found = set()
    for pat in CERT_PATTERNS:
        for m in re.finditer(pat, text, re.IGNORECASE):
            found.add(m.group(0).strip())
    return sorted(found)


def _extract_languages(text: str) -> list[str]:
    found = set()
    for pat in LANG_PATTERNS:
        for m in re.finditer(pat, text, re.IGNORECASE):
            found.add(m.group(0).strip())
    return sorted(found)


def _extract_job_changes(text: str) -> int:
    """Extraer número total de cambios de empleo (empleadores - 1)."""
    # Buscar rangos de años: 2018-2020, 2020-2022, 2022-presente, etc.
    ranges = re.findall(r'\b(20\d{2})\s*[-–]\s*(20\d{2}|presente|actualidad)\b', text, re.IGNORECASE)
    if not ranges:
        return 0
    # Cada rango = un empleador. Cambios = empleadores - 1
    return max(0, len(ranges) - 1)


def _extract_gaps_meses(text: str) -> int:
    """Estimar gaps laborales en meses."""
    # Buscar gaps: periodos sin empleo > 3 meses
    # Patrón: año_fin empleo anterior - año_inicio empleo siguiente > 1 año
    ranges = re.findall(r'\b(20\d{2})\s*[-–]\s*(20\d{2}|presente|actualidad)\b', text, re.IGNORECASE)
    if len(ranges) < 2:
        return 0
    
    gaps = 0
    for i in range(len(ranges) - 1):
        end_prev = ranges[i][1]
        start_next = ranges[i+1][0]
        try:
            end_year = int(end_prev) if end_prev not in ('presente', 'actualidad') else datetime.date.today().year
            start_year = int(start_next)
            if start_year - end_year > 1:
                gaps += (start_year - end_year - 1) * 12
        except ValueError:
            pass
    return gaps


def years_of_experience(text: str) -> tuple[float, str]:
    n = norm(text)
    m = [int(x) for x in re.findall(r"(\d{1,2})\s*\+?\s*(?:anos|years)", n)]
    if m:
        return float(max(m)), "declarada"
    now = datetime.date.today().year
    ys = [int(y) for y in re.findall(r"\b(19[9]\d|20[0-4]\d)\b", text) if int(y) <= now]
    if len(ys) >= 2:
        return float(min(max(ys) - min(ys), 40)), "estimada por fechas"
    return 0.0, "no detectada"


def education(text: str) -> str:
    n = norm(text)
    for key, label in EDU:
        if key in n:
            return label
    return "No detectada"


def snippet(text: str, term: str, width: int = 70) -> str:
    n = norm(text)
    i = n.find(norm(term))
    if i < 0:
        return ""
    a, b = max(0, i - width // 2), min(len(text), i + len(term) + width // 2)
    return "…" + " ".join(text[a:b].split()) + "…"


def matched_term(n: str, item: dict) -> str | None:
    """Devuelve el término (nombre o sinónimo) del requisito que aparece en el texto normalizado."""
    for t in [item["name"], *item.get("synonyms", [])]:
        if has_term(n, t):
            return t
    return None


def extract_profile(text: str, items: list[dict], use_llm: bool | None = None, custom_instructions: str = "") -> dict:
    """Extraer perfil de CV.
    
    Args:
        text: Texto del CV anonimizado
        items: Requisitos de la vacante
        use_llm: Si usar LLM. None = auto (usar si modelo disponible y rápido)
        custom_instructions: Instrucciones personalizadas del reclutador para guiar al LLM
    """
    n = norm(text)
    hits = {it["name"]: matched_term(n, it) for it in items}
    must = [i["name"] for i in items if i["mandatory"]]
    nice = [i["name"] for i in items if not i["mandatory"]]
    years, how = years_of_experience(text)
    
    # Extraer certificaciones, idiomas, cambios de empleo y gaps con regex
    certifications = _extract_certifications(text)
    languages = _extract_languages(text)
    job_changes_2y = _extract_job_changes(text)
    gaps_meses = _extract_gaps_meses(text)
    
    # Perfil base con reglas (regex)
    profile = {
        "must_found": [m for m in must if hits[m]],
        "nice_found": [m for m in nice if hits[m]],
        "years": years,
        "years_how": how,
        "education": education(text),
        "certifications": certifications,
        "languages": languages,
        "job_changes_2y": job_changes_2y,
        "gaps_meses": gaps_meses,
        "method": "reglas",
    }
    
    # Usar LLM solo si está explícitamente pedido y no es mock
    if use_llm is None:
        use_llm = llm.is_llm_available()
    
    if use_llm:
        system_prompt = (
            "Extrae del CV estos campos en JSON:\n"
            "gaps_meses: 0, job_changes_2y: 0, overqualified: false, location_mismatch: false\n"
            "Solo JSON. Sin texto extra."
        )
        if custom_instructions:
            system_prompt += f"\nInstrucciones: {custom_instructions}"
        
        # Limitar CV a ~150 chars para ventana de contexto pequeña del modelo
        cv_short = text[:150]
        data = llm.complete_json(
            f"Obligatorios: {must}\nDeseables: {nice}\nCV: {cv_short}",
            system_prompt
        )
        if data and isinstance(data.get("years"), (int, float)) and data["years"] > 0:
            years = float(data["years"])
            how = "interpretada por modelo"
        if data:
            # Merge LLM results with regex results (union) para campos básicos
            profile["must_found"] = sorted(set(profile["must_found"]) | set([t for t in data.get("must_found", []) if t in must]))
            profile["nice_found"] = sorted(set(profile["nice_found"]) | set([t for t in data.get("nice_found", []) if t in nice]))
            profile["years"] = years
            profile["years_how"] = how
            profile["education"] = (str(data.get("education"))[:60] if data.get("education") else "")
            # Usar LLM solo para campos difíciles de extraer con regex
            profile["overqualified"] = bool(data.get("overqualified", False))
            profile["location_mismatch"] = bool(data.get("location_mismatch", False))
            # Mantener certificaciones, idiomas, job_changes, gaps extraídos con regex
            profile["certifications"] = certifications
            profile["languages"] = languages
            profile["job_changes_2y"] = job_changes_2y
            profile["gaps_meses"] = gaps_meses
            profile["method"] = f"LLM ({llm.provider()}) + reglas"
        else:
            profile["method"] = "reglas (fallback LLM fallido)"
            profile["certifications"] = certifications
            profile["languages"] = languages
            profile["job_changes_2y"] = job_changes_2y
            profile["gaps_meses"] = gaps_meses
    
    profile["evidence"] = {t: snippet(text, hits.get(t) or t) for t in profile["must_found"] + profile["nice_found"]}
    return profile