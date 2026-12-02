"""Capa mínima para modelos de lenguaje.

LLM_PROVIDER = mock | ollama | anthropic | openai | nvidia
Si el proveedor falla, devuelve None y el sistema usa su método por reglas.
"""
import json
import os
import re
import urllib.request
from typing import Optional

# OpenAI client (optional, for NVIDIA and OpenAI providers)
try:
    from openai import OpenAI
    _HAS_OPENAI = True
except ImportError:
    _HAS_OPENAI = False


_provider_cache: str | None = None


def _read_provider_from_env_file() -> str:
    """Leer LLM_PROVIDER del archivo .env (fallback cuando el entorno no lo define)."""
    global _provider_cache
    if _provider_cache is not None:
        return _provider_cache
    try:
        with open(".env", "r") as f:
            for line in f:
                if line.startswith("LLM_PROVIDER="):
                    _provider_cache = line.strip().split("=", 1)[1].lower()
                    return _provider_cache
    except Exception:
        pass
    _provider_cache = "mock"
    return "mock"


def provider() -> str:
    # El entorno explícito gana (tests fuerzan mock por monkeypatch);
    # si no está definido, se cae al archivo .env y finalmente a mock.
    env = os.environ.get("LLM_PROVIDER")
    if env:
        return env.lower()
    return _read_provider_from_env_file()


# Cache para disponibilidad de LLM (evita llamadas de test repetidas)
_llm_available_cache: dict[str, bool] = {}


def is_llm_available() -> bool:
    """Verifica si el LLM configurado está disponible (con cache)."""
    p = provider()
    # No cachear proveedor mock para evitar contaminación entre tests
    if p == "mock":
        return False
    if p in _llm_available_cache:
        return _llm_available_cache[p]
    # Test rápido: intenta una completion simple
    try:
        result = complete("test", "")
        available = result is not None
    except Exception:
        available = False
    _llm_available_cache[p] = available
    return available


def reset_llm_cache() -> None:
    """Limpia cache de disponibilidad (útil tras cambiar API key)."""
    global _llm_available_cache
    _llm_available_cache = {}


def _post(url: str, payload: dict, headers: dict, timeout: int = 90) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _get_openai_client(base_url: str, api_key: str) -> Optional["OpenAI"]:
    """Crea cliente OpenAI si la librería está disponible."""
    if not _HAS_OPENAI:
        return None
    try:
        return OpenAI(base_url=base_url, api_key=api_key)
    except Exception:
        return None


def complete(prompt: str, system: str = "") -> str | None:
    p = provider()
    try:
        if p == "ollama":
            out = _post(
                os.getenv("OLLAMA_URL", "http://localhost:11434") + "/api/generate",
                {"model": os.getenv("OLLAMA_MODEL", "llama3.1:8b"), "prompt": prompt, "system": system, "stream": False},
                {"Content-Type": "application/json"},
            )
            return out.get("response")
        if p == "anthropic":
            key = os.getenv("ANTHROPIC_API_KEY", "")
            if not key:
                return None
            out = _post(
                "https://api.anthropic.com/v1/messages",
                {
                    "model": os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
                    "max_tokens": 800,
                    "system": system,
                    "messages": [{"role": "user", "content": prompt}],
                },
                {"content-type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"},
            )
            return "".join(b.get("text", "") for b in out.get("content", []))
        if p == "openai":
            key = os.getenv("OPENAI_API_KEY", "")
            if not key:
                return None
            client = _get_openai_client("https://api.openai.com/v1", key)
            if client:
                resp = client.chat.completions.create(
                    model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                    max_tokens=800,
                    temperature=0.1,
                    messages=[
                        *([{"role": "system", "content": system}] if system else []),
                        {"role": "user", "content": prompt}
                    ],
                )
                return resp.choices[0].message.content
            # Fallback to urllib
            out = _post(
                "https://api.openai.com/v1/chat/completions",
                {
                    "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                    "max_tokens": 800,
                    "temperature": 0.1,
                    "messages": [
                        *([{"role": "system", "content": system}] if system else []),
                        {"role": "user", "content": prompt}
                    ],
                },
                {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            )
            return out.get("choices", [{}])[0].get("message", {}).get("content")
        if p == "nvidia":
            key = os.getenv("NVIDIA_API_KEY", "")
            if not key:
                return None
            # Retry logic for NVIDIA API (transient failures common)
            import time
            max_retries = 3
            base_delay = 1.0
            
            for attempt in range(max_retries):
                try:
                    # Usar OpenAI client con endpoint de NVIDIA (compatible con OpenAI API)
                    client = _get_openai_client("https://integrate.api.nvidia.com/v1", key)
                    if client:
                        resp = client.chat.completions.create(
                            model=os.getenv("NVIDIA_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
                            max_tokens=800,
                            temperature=0.0,  # Deterministic for JSON
                            messages=[
                                *([{"role": "system", "content": system}] if system else []),
                                {"role": "user", "content": prompt}
                            ],
                        )
                        content = resp.choices[0].message.content
                        if content:
                            return content
                    else:
                        # Fallback to urllib
                        out = _post(
                            "https://integrate.api.nvidia.com/v1/chat/completions",
                            {
                                "model": os.getenv("NVIDIA_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
                                "max_tokens": 800,
                                "temperature": 0.0,
                                "messages": [
                                    *([{"role": "system", "content": system}] if system else []),
                                    {"role": "user", "content": prompt}
                                ],
                            },
                            {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                        )
                        content = out.get("choices", [{}])[0].get("message", {}).get("content")
                        if content:
                            return content
                except Exception as e:
                    if attempt == max_retries - 1:
                        return None
                    time.sleep(base_delay * (2 ** attempt))  # Exponential backoff
            return None
    except Exception:
        return None
    return None


def complete_json(prompt: str, system: str = "") -> dict | None:
    text = complete(prompt, system)
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None