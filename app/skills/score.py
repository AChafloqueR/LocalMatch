"""Skill 3 · Puntuar: puntaje transparente 0-100 (el LLM no decide el puntaje).

Scoring inteligente v2:
- Pesos configurables por vacante (weights_json)
- Curva de experiencia no lineal (exp_curve: lineal, sqrt, log, step)
- Penalizaciones configurables (penalties_json)
- Bonificaciones configurables (bonuses_json, tope +15)
"""
import json
import math
from typing import Any

# Pesos por defecto (compatibilidad hacia atrás)
DEFAULT_WEIGHTS = {"must": 0.50, "nice": 0.15, "exp": 0.20, "sem": 0.15}
DEFAULT_EXP_CURVE = "lineal"
MAX_BONUS_POINTS = 15


def _coverage(items: list[dict], found: list[str]) -> float:
    """Cobertura ponderada de items hallados."""
    total = sum(i["weight"] for i in items)
    if not total:
        return 1.0
    return sum(i["weight"] for i in items if i["name"] in found) / total


def _get_vacancy_weights(vac: dict) -> dict[str, float]:
    """Obtiene pesos de la vacante o usa defaults."""
    w_json = vac.get("weights_json")
    if w_json:
        try:
            w = json.loads(w_json)
            # Validar que sumen ~1.0
            s = sum(w.values())
            if abs(s - 1.0) < 0.01:
                return {k: float(w.get(k, DEFAULT_WEIGHTS[k])) for k in DEFAULT_WEIGHTS}
        except (json.JSONDecodeError, TypeError):
            pass
    return DEFAULT_WEIGHTS


def _get_exp_curve(vac: dict) -> str:
    """Obtiene curva de experiencia de la vacante."""
    curve = vac.get("exp_curve")
    if curve in ("lineal", "sqrt", "log", "step"):
        return curve
    return DEFAULT_EXP_CURVE


def _apply_exp_curve(ratio: float, curve: str) -> float:
    """Aplica curva no lineal a ratio años/min_years (0-1)."""
    ratio = max(0.0, min(1.0, ratio))
    if curve == "lineal":
        return ratio
    if curve == "sqrt":
        return math.sqrt(ratio)
    if curve == "log":
        # log(1 + 9*ratio) / log(10) → 0 en 0, 1 en 1
        return math.log1p(9 * ratio) / math.log(10)
    if curve == "step":
        if ratio >= 1.0:
            return 1.0
        if ratio >= 0.5:
            return 0.5
        return 0.0
    return ratio


def _calculate_experience_score(vac: dict, profile: dict) -> tuple[float, str]:
    """Calcula score de experiencia (0-1) y descripción del método."""
    min_years = float(vac.get("min_years") or 0)
    years = profile.get("years", 0.0) or 0.0
    curve = _get_exp_curve(vac)
    
    if min_years > 0:
        ratio = years / min_years
        exp_score = _apply_exp_curve(ratio, curve)
        how = f"{profile.get('years_how', 'declarada')} (curva {curve})"
    elif years > 0:
        # Sin requisito mínimo: normalizar contra 40 años máx
        ratio = years / 40
        exp_score = _apply_exp_curve(ratio, curve)
        how = f"{profile.get('years_how', 'declarada')} (curva {curve}, sin mínimo)"
    else:
        exp_score = 0.0
        how = "no detectada"
    
    return exp_score, how


def _parse_json_field(vac: dict, field: str, default: list) -> list[dict[str, Any]]:
    """Parsea campo JSON de la vacante con fallback."""
    raw = vac.get(field)
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, TypeError):
            pass
    return default


def _apply_penalties(base_score: float, vac: dict, profile: dict) -> tuple[float, list[dict]]:
    """Aplica penalizaciones configurables. Retorna (score_ajustado, lista_penalizaciones_aplicadas)."""
    penalties = _parse_json_field(vac, "penalties_json", [])
    if not penalties:
        return base_score, []
    
    adjusted = base_score
    applied = []
    
    for p in penalties:
        ptype = p.get("type")
        factor = float(p.get("factor", 1.0))
        threshold = p.get("threshold")
        
        if ptype == "gap_meses":
            # Requiere que el profile tenga info de gaps (futuro: extraer de CV)
            # Por ahora placeholder: si profile tiene 'gaps_meses' > threshold
            gaps = profile.get("gaps_meses", 0)
            if gaps > (threshold or 6):
                penalty_factor = factor ** ((gaps - (threshold or 6)) // 6 + 1)
                adjusted *= penalty_factor
                applied.append({"type": "gap_meses", "factor": penalty_factor, "detail": f"Gap de {gaps} meses"})
        
        elif ptype == "job_hopping":
            changes = profile.get("job_changes_2y", 0)
            if changes > (threshold or 2):
                penalty_factor = factor ** (changes - (threshold or 2))
                adjusted *= penalty_factor
                applied.append({"type": "job_hopping", "factor": penalty_factor, "detail": f"{changes} cambios en 2 años"})
        
        elif ptype == "overqualified":
            # Placeholder: si education nivel >> requerido
            if profile.get("overqualified", False):
                adjusted *= factor
                applied.append({"type": "overqualified", "factor": factor, "detail": "Sobrecalificado"})
        
        elif ptype == "ubicacion":
            # Placeholder: si district no coincide
            if profile.get("location_mismatch", False):
                adjusted *= factor
                applied.append({"type": "ubicacion", "factor": factor, "detail": "Ubicación no coincide"})
    
    return round(adjusted, 1), applied


def _apply_bonuses(base_score: float, vac: dict, profile: dict) -> tuple[float, list[dict]]:
    """Aplica bonificaciones configurables (tope MAX_BONUS_POINTS). Retorna (score_final, lista_bonificaciones)."""
    bonuses = _parse_json_field(vac, "bonuses_json", [])
    if not bonuses:
        return base_score, []
    
    # Calcular bonificaciones por tipo
    bonus_details = []
    
    for b in bonuses:
        btype = b.get("type")
        points = float(b.get("points", 0))
        max_pts = float(b.get("max", points))
        
        if btype == "certificaciones":
            count = len(profile.get("certifications", []))
            if count > 0:
                bonus = min(count * points, max_pts)
                bonus_details.append({"type": "certificaciones", "raw_points": bonus, "detail": f"{count} certificación(es)"})
        
        elif btype == "proyectos_oss":
            count = len(profile.get("oss_projects", []))
            if count > 0:
                bonus = min(count * points, max_pts)
                bonus_details.append({"type": "proyectos_oss", "raw_points": bonus, "detail": f"{count} proyecto(s) open source"})
        
        elif btype == "herramientas_extra":
            # Herramientas deseables adicionales halladas más allá de lo requerido
            nice_found = profile.get("nice_found", [])
            nice_items = [i["name"] for i in vac["items"] if not i["mandatory"]]
            extra = [n for n in nice_found if n not in nice_items]  # solo las que no eran requisitos
            count = len(extra)
            if count > 0:
                bonus = min(count * points, max_pts)
                bonus_details.append({"type": "herramientas_extra", "raw_points": bonus, "detail": f"{count} herramienta(s) extra: {', '.join(extra)}"})
        
        elif btype == "idiomas":
            count = len(profile.get("languages", []))
            if count > 0:
                bonus = min(count * points, max_pts)
                bonus_details.append({"type": "idiomas", "raw_points": bonus, "detail": f"{count} idioma(s) extra"})
    
    # Tope total de bonificaciones: si excede MAX_BONUS_POINTS, reducir proporcionalmente
    total_raw = sum(b["raw_points"] for b in bonus_details)
    if total_raw > MAX_BONUS_POINTS:
        factor = MAX_BONUS_POINTS / total_raw
        applied = []
        for b in bonus_details:
            final_pts = round(b["raw_points"] * factor, 1)
            applied.append({"type": b["type"], "points": final_pts, "detail": b["detail"]})
        total_bonus = MAX_BONUS_POINTS
    else:
        applied = [{"type": b["type"], "points": b["raw_points"], "detail": b["detail"]} for b in bonus_details]
        total_bonus = total_raw
    
    final_score = min(base_score + total_bonus, 100.0)
    
    return round(final_score, 1), applied


def score_candidate(vac: dict, profile: dict, semantic: float) -> dict:
    """Calcular puntuación 0-100 para un candidato (v2: scoring inteligente).
    
    Fórmula determinista: no usa LLM. Perfecto para 8GB VRAM.
    
    Args:
        vac: Datos de la vacante (incluye weights_json, exp_curve, penalties_json, bonuses_json)
        profile: Perfil extraído del CV
        semantic: Similitud semántica TF-IDF (0-1)
    """
    items = vac["items"]
    must_items = [i for i in items if i["mandatory"]]
    nice_items = [i for i in items if not i["mandatory"]]
    
    # Coberturas
    must_cov = _coverage(must_items, profile["must_found"])
    nice_cov = _coverage(nice_items, profile["nice_found"])
    
    # Experiencia con curva configurable
    exp_score, exp_how = _calculate_experience_score(vac, profile)
    
    # Semántica
    sem = min(semantic / 0.35, 1.0) if semantic else 0.0
    
    # Pesos de la vacante
    weights = _get_vacancy_weights(vac)
    
    # Score base ponderado
    parts = {"must": must_cov, "nice": nice_cov, "exp": exp_score, "sem": sem}
    base_total = 100 * sum(weights[k] * v for k, v in parts.items())
    
    # Penalizaciones
    after_penalties, penalties_applied = _apply_penalties(base_total, vac, profile)
    
    # Bonificaciones
    final_total, bonuses_applied = _apply_bonuses(after_penalties, vac, profile)
    
    # Requisitos obligatorios faltantes
    missing = [i["name"] for i in must_items if i["name"] not in profile["must_found"]]
    
    return {
        "total": round(final_total, 1),
        "parts": {k: round(v * 100, 1) for k, v in parts.items()},
        "weights": weights,
        "must_missing": missing,
        "meets_mandatory": not missing,
        "semantic_raw": round(semantic, 3),
        "exp_years": round(profile.get("years", 0.0) or 0.0, 1),
        "exp_how": exp_how,
        "exp_curve": _get_exp_curve(vac),
        "penalties_applied": penalties_applied,
        "bonuses_applied": bonuses_applied,
        "base_score": round(base_total, 1),
        "score_after_penalties": round(after_penalties, 1),
    }