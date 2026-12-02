"""Skill 4 · Explicar: justificación en lenguaje claro para el jefe de área."""
from .. import llm


def _format_penalties(penalties: list[dict]) -> str:
    if not penalties:
        return ""
    parts = []
    for p in penalties:
        factor_pct = round((1 - p.get("factor", 1)) * 100)
        parts.append(f"{p['type']} (-{factor_pct}%: {p.get('detail', '')})")
    return " Penalizaciones: " + "; ".join(parts) + "."


def _format_bonuses(bonuses: list[dict]) -> str:
    if not bonuses:
        return ""
    parts = []
    for b in bonuses:
        parts.append(f"{b['type']} (+{b['points']:.1f} pts: {b.get('detail', '')})")
    return " Bonificaciones: " + "; ".join(parts) + "."


def explain(vac: dict, profile: dict, sc: dict) -> str:
    must_n = len(vac["must_list"])
    base = (
        f"Cumple {len(profile['must_found'])} de {must_n} requisitos obligatorios"
        + (f" ({', '.join(profile['must_found'])})" if profile["must_found"] else "")
        + ". "
    )
    if sc["must_missing"]:
        base += f"No cumple requisitos excluyentes (no se evidenció): {', '.join(sc['must_missing'])}. "
    if profile["nice_found"]:
        base += f"Aporta además: {', '.join(profile['nice_found'])}. "
    
    # Experiencia con detalle de curva
    mn = vac.get("min_years") or 0
    exp_how = sc.get("exp_how", profile.get("years_how", "declarada"))
    base += f"Experiencia {exp_how}: {profile['years']:.0f} año(s)" + (f" (mínimo pedido: {mn:g})." if mn else ".")
    base += f" Formación: {profile['education']}."
    
    # Penalizaciones y bonificaciones
    if sc.get("penalties_applied"):
        base += _format_penalties(sc["penalties_applied"])
    if sc.get("bonuses_applied"):
        base += _format_bonuses(sc["bonuses_applied"])
    
    # Score base vs final
    if sc.get("base_score") is not None and sc.get("total") != sc.get("base_score"):
        base += f" Score base: {sc['base_score']:.1f} → final: {sc['total']:.1f}."
    
    # Añadir certificaciones e idiomas si existen (para que el LLM los mencione)
    extras = []
    if profile.get("certifications"):
        extras.append(f"Certificaciones: {', '.join(profile['certifications'])}")
    if profile.get("languages"):
        extras.append(f"Idiomas: {', '.join(profile['languages'])}")
    if extras:
        base += " " + ". ".join(extras) + "."
    
    if llm.is_llm_available():
        system_prompt = (
            "Eres un asistente experto en selección de personal. Redacta una justificación clara, "
            "profesional y concisa (2-3 oraciones) para un jefe de área, explicando por qué el "
            "candidato obtuvo el puntaje indicado.\n\n"
            "REGLAS:\n"
            "- Usa SOLO los datos proporcionados, no inventes información\n"
            "- No menciones género, edad, nombre, ni datos personales\n"
            "- Sé específico: menciona requisitos clave, experiencia, formación\n"
            "- Si hay penalizaciones/bonificaciones, explícalas brevemente\n"
            "- Tono: objetivo, neutral, directo\n"
            "- Español neutro (evita regionalismos)\n"
        )
        custom_instructions = vac.get("custom_instructions", "")
        if custom_instructions:
            system_prompt += f"\n\nINSTRUCCIONES DEL RECLUTADOR: {custom_instructions}"
        
        text = llm.complete(
            f"PUESTO: {vac['title']}\nPUNTAJE FINAL: {sc['total']}/100\nDATOS DEL CANDIDATO: {base}",
            system=system_prompt,
        )
        if text:
            return text.strip()
    return base