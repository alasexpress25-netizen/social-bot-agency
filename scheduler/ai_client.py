"""
ai_client.py
------------
Cliente de IA UNICO para los scripts del scheduler y para los agentes
(estratega, creativo, community manager, analista, coordinador).

Por que existe: hasta ahora cada script (content_planner.py,
post_scheduler.py, reviews_monitor.py, ...) tenia su propia copia de
_call_groq / _call_gemini / _call_openai / _call_claude y de la logica de
fallback. Cada vez que Groq o Google jubilaban un modelo habia que
corregirlo en 4 o 5 lugares. Aca queda todo en un solo archivo.

Uso tipico (desde cualquier script en scheduler/):

    from ai_client import call_ai_json, call_ai_json_meta

    # Reemplazo directo de la funcion que ya existia en content_planner.py:
    data = call_ai_json("gemini", system_prompt, user_prompt)

    # Version para agentes: devuelve ademas metadatos para guardar en
    # socialbot_agent_runs (proveedor real, modelo, si uso fallback, etc.)
    data, meta = call_ai_json_meta(
        "gemini", system_prompt, user_prompt,
        scope="AGENTS",            # usa GEMINI_API_KEY_AGENTS si existe
        temperature=0.3,
        required_keys=("insights",),
    )

Keys (variables de entorno / GitHub Secrets), por proveedor:
    GEMINI_API_KEY, GROQ_API_KEY, OPENAI_API_KEY, CLAUDE_API_KEY
Con scope="AGENTS" se busca primero <KEY>_AGENTS (ej. GROQ_API_KEY_AGENTS)
y si no existe se usa la key base. Es el mismo criterio que ya usa
content_planner.py con *_CONTENT_PLAN: cuota separada por tipo de tarea.

Modelos (opcional, para no tocar codigo cuando un proveedor jubila uno):
    GEMINI_MODEL, GROQ_MODEL, OPENAI_MODEL, CLAUDE_MODEL

Fallback automatico (igual que antes):
    gemini -> groq     |     groq -> gemini     |     openai / claude: sin fallback
Se puede cambiar con fallbacks=[...] o desactivar con fallbacks=None.
Un proveedor sin API key se saltea sin error.

Pruebas:
    python scheduler/ai_client.py --selftest          # offline, sin red ni keys
    python scheduler/ai_client.py --ping gemini       # prueba real (necesita la key)
    python scheduler/ai_client.py --ping groq --scope AGENTS
"""

import json
import os
import re
import sys
import time

import requests

PROVIDERS = ("gemini", "groq", "openai", "claude")

DEFAULT_MODELS = {
    # "gemini-flash-latest": alias al ultimo Flash estable (Google jubila
    # versiones fijas seguido).
    "gemini": "gemini-flash-latest",
    # Mismo modelo que ya usan post_scheduler.py y content_planner.py.
    "groq": "openai/gpt-oss-120b",
    "openai": "gpt-4o-mini",
    "claude": "claude-sonnet-4-6",
}

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class AIError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def get_key(provider, scope=None):
    """API key del proveedor; con scope intenta primero <KEY>_<SCOPE>."""
    base = f"{provider.upper()}_API_KEY"
    if scope:
        scoped = os.environ.get(f"{base}_{scope.upper()}")
        if scoped:
            return scoped
    return os.environ.get(base) or None


def get_model(provider):
    return os.environ.get(f"{provider.upper()}_MODEL") or DEFAULT_MODELS[provider]


# ---------------------------------------------------------------------------
# HTTP con un reintento ante 429/5xx/timeout
# ---------------------------------------------------------------------------
def _post_json(url, headers, payload, timeout, retries=1, backoff=4):
    last = None
    for attempt in range(retries + 1):
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError) as e:
            last = AIError(f"red/timeout: {type(e).__name__}")
        else:
            if r.status_code < 400:
                try:
                    return r.json()
                except ValueError:
                    raise AIError("la respuesta HTTP no es JSON")
            last = AIError(f"HTTP {r.status_code}: {r.text[:300]}", status=r.status_code)
            if r.status_code not in RETRYABLE_STATUS:
                raise last
        if attempt < retries:
            time.sleep(backoff * (attempt + 1))
    raise last


# ---------------------------------------------------------------------------
# Proveedores. Todos devuelven el TEXTO crudo de la respuesta.
# ---------------------------------------------------------------------------
def _call_gemini(key, model, system, user, temperature, timeout, max_tokens):
    gen = {"temperature": temperature, "responseMimeType": "application/json"}
    if max_tokens:
        gen["maxOutputTokens"] = max_tokens
    data = _post_json(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        # La key va en header (no en la URL) para que no quede en logs.
        {"Content-Type": "application/json", "x-goog-api-key": key},
        {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": gen,
        },
        timeout,
    )
    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    except (KeyError, IndexError, TypeError):
        text = ""
    if (data.get("candidates") or [{}])[0].get("finishReason") == "MAX_TOKENS":
        raise AIError("Gemini cortó la respuesta por límite de tokens (MAX_TOKENS)")
    if not text.strip():
        first = (data.get("candidates") or [{}])[0]
        reason = (data.get("promptFeedback") or {}).get("blockReason") or first.get("finishReason")
        raise AIError(f"Gemini sin texto (motivo: {reason})")
    return text.strip()


def _call_openai_compat(url, key, model, system, user, temperature, timeout, max_tokens):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
        "response_format": {"type": "json_object"},
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    data = _post_json(
        url,
        {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        payload,
        timeout,
    )
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        text = None
    if not text or not text.strip():
        raise AIError("respuesta sin contenido")
    return text.strip()


def _call_groq(key, model, system, user, temperature, timeout, max_tokens):
    return _call_openai_compat(
        "https://api.groq.com/openai/v1/chat/completions",
        key, model, system, user, temperature, timeout, max_tokens,
    )


def _call_openai(key, model, system, user, temperature, timeout, max_tokens):
    return _call_openai_compat(
        "https://api.openai.com/v1/chat/completions",
        key, model, system, user, temperature, timeout, max_tokens,
    )


def _call_claude(key, model, system, user, temperature, timeout, max_tokens):
    data = _post_json(
        "https://api.anthropic.com/v1/messages",
        {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        {
            "model": model,
            "max_tokens": max_tokens or 4000,
            "temperature": min(max(temperature, 0.0), 1.0),
            "system": system + " Respondé EXCLUSIVAMENTE con el JSON pedido, sin texto antes ni después, sin markdown, sin ```.",
            "messages": [{"role": "user", "content": user}],
        },
        timeout,
    )
    try:
        text = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
    except (KeyError, TypeError):
        text = ""
    if not text.strip():
        raise AIError("Claude sin texto")
    return text.strip()


_CALLERS = {
    "gemini": _call_gemini,
    "groq": _call_groq,
    "openai": _call_openai,
    "claude": _call_claude,
}


# ---------------------------------------------------------------------------
# Parseo tolerante de JSON (fences ```json, texto antes/despues, etc.)
# ---------------------------------------------------------------------------
def parse_json(raw):
    if raw is None:
        raise AIError("respuesta vacía")
    text = raw.strip().lstrip("\ufeff")
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9]*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text)
    try:
        return json.loads(text)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    # Texto antes/despues del JSON: se decodifica desde la PRIMERA llave o
    # corchete. Si eso falla (tipicamente JSON truncado por limite de tokens)
    # se rinde: antes se seguia buscando mas adentro y se devolvia un
    # fragmento interno (ej. un solo "finding") como si fuera la respuesta.
    # Se prefieren objetos {...} (lo que piden los prompts) antes que listas.
    for opener in "{[":
        i = text.find(opener)
        if i == -1:
            continue
        try:
            obj, _ = decoder.raw_decode(text[i:])
            return obj
        except ValueError:
            raise AIError(f"JSON incompleto o inválido (¿cortado por límite de tokens?): {text[:120]!r}...")
    raise AIError(f"la respuesta no es JSON válido: {text[:200]!r}")


# ---------------------------------------------------------------------------
# API publica
# ---------------------------------------------------------------------------
def _shape(data):
    """Descripcion corta de lo que devolvio el modelo (para el log de fallas)."""
    if isinstance(data, dict):
        return "objeto con claves " + str(list(data)[:8])
    if isinstance(data, list):
        return f"lista de {len(data)}" + (f" ({_shape(data[0])})" if data else "")
    return type(data).__name__


def _unwrap_json(data, required_keys):
    """Algunos modelos envuelven la respuesta: [{...}] o {"analysis": {...}}.
    Si hay claves requeridas y el contenido envuelto las trae, se usa ese."""
    if not required_keys:
        return data
    for _ in range(2):
        if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
            data = data[0]
        if isinstance(data, dict) and not all(k in data for k in required_keys):
            inner = [v for v in data.values() if isinstance(v, dict) and all(k in v for k in required_keys)]
            if len(inner) == 1:
                data = inner[0]
    return data


def _build_chain(requested, fallbacks):
    if fallbacks == "auto":
        extra = {"gemini": ["groq"], "groq": ["gemini"]}.get(requested, [])
    elif not fallbacks:
        extra = []
    else:
        extra = [p for p in fallbacks if p in PROVIDERS]
    return [requested] + [p for p in extra if p != requested]


def call_ai_json_meta(
    provider,
    system_prompt,
    user_prompt,
    *,
    scope=None,
    temperature=0.8,
    timeout=90,
    max_tokens=None,
    fallbacks="auto",
    required_keys=(),
):
    """
    Devuelve (data, meta). Lanza AIError si ningun proveedor de la cadena
    respondio con un JSON valido (y con required_keys, si se pidieron).

    meta = {requested, provider, model, used_fallback, latency_ms, attempts}
    """
    requested = (provider or "gemini").strip().lower()
    if requested not in PROVIDERS:
        requested = "gemini"
    chain = _build_chain(requested, fallbacks)

    attempts = []
    started = time.time()
    for idx, p in enumerate(chain):
        key = get_key(p, scope)
        if not key:
            attempts.append({"provider": p, "ok": False, "error": "sin API key"})
            continue
        model = get_model(p)
        try:
            raw = _CALLERS[p](key, model, system_prompt, user_prompt, temperature, timeout, max_tokens)
            data = _unwrap_json(parse_json(raw), required_keys)
            missing = [k for k in required_keys if not (isinstance(data, dict) and k in data)]
            if missing:
                raise AIError(f"faltan claves en el JSON: {missing} (llego: {_shape(data)})")
        except Exception as e:  # noqa: BLE001 - cualquier falla => probar el siguiente
            msg = str(e) if isinstance(e, AIError) else f"{type(e).__name__}: {e}"
            attempts.append({"provider": p, "ok": False, "error": msg[:300]})
            more = idx < len(chain) - 1
            print(f"  ! {p} falló ({msg[:200]})" + (", probando el siguiente proveedor..." if more else ""))
            continue
        attempts.append({"provider": p, "ok": True, "model": model})
        return data, {
            "requested": requested,
            "provider": p,
            "model": model,
            "used_fallback": p != requested,
            "latency_ms": int((time.time() - started) * 1000),
            "attempts": attempts,
        }

    detail = "; ".join(f"{a['provider']}: {a['error']}" for a in attempts if not a["ok"])
    raise AIError(f"ningún proveedor respondió ({detail})")


def call_ai_json(provider, system_prompt, user_prompt, **kwargs):
    """Compatible con la firma vieja de content_planner.call_ai_json()."""
    data, _meta = call_ai_json_meta(provider, system_prompt, user_prompt, **kwargs)
    return data


# ---------------------------------------------------------------------------
# Autotest offline y ping real
# ---------------------------------------------------------------------------
def _selftest():
    failures = []

    def check(name, cond):
        print(("  ok   " if cond else "  FAIL ") + name)
        if not cond:
            failures.append(name)

    def raises(fn):
        try:
            fn()
        except AIError:
            return True
        return False

    # parse_json
    check("json plano", parse_json('{"a": 1}') == {"a": 1})
    check("json con fence", parse_json('```json\n{"a": 1}\n```') == {"a": 1})
    check("json con texto antes y despues", parse_json('Claro! {"a": {"b": 2}} Espero que sirva') == {"a": {"b": 2}})
    check("prefiere objeto sobre [1] en prosa", parse_json('Ver [1]. {"a": 1}') == {"a": 1})
    check("lista valida", parse_json("[1, 2]") == [1, 2])
    check("invalido lanza AIError", raises(lambda: parse_json("no hay json aca")))
    check("vacio lanza AIError", raises(lambda: parse_json(None)))

    # cadena de fallback
    check("gemini -> groq", _build_chain("gemini", "auto") == ["gemini", "groq"])
    check("groq -> gemini", _build_chain("groq", "auto") == ["groq", "gemini"])
    check("claude sin fallback", _build_chain("claude", "auto") == ["claude"])
    check("fallbacks=None desactiva", _build_chain("gemini", None) == ["gemini"])
    check("fallbacks explicito", _build_chain("gemini", ["claude", "gemini"]) == ["gemini", "claude"])

    # keys con scope
    saved = {k: os.environ.get(k) for k in ("GROQ_API_KEY", "GROQ_API_KEY_AGENTS", "GEMINI_API_KEY", "GEMINI_API_KEY_AGENTS")}
    try:
        for k in saved:
            os.environ.pop(k, None)
        check("sin key => None", get_key("groq") is None)
        os.environ["GROQ_API_KEY"] = "base"
        check("key base", get_key("groq", "AGENTS") == "base")
        os.environ["GROQ_API_KEY_AGENTS"] = "scoped"
        check("key con scope gana", get_key("groq", "AGENTS") == "scoped")
        check("sin scope usa base", get_key("groq") == "base")

        # flujo con proveedores falsos
        real = dict(_CALLERS)
        os.environ["GEMINI_API_KEY"] = "g"
        try:
            def boom(*a, **k):
                raise AIError("HTTP 503", status=503)

            _CALLERS["gemini"] = boom
            _CALLERS["groq"] = lambda *a, **k: '```json\n{"ok": true}\n```'
            data, meta = call_ai_json_meta("gemini", "s", "u")
            check("fallback gemini->groq", data == {"ok": True} and meta["provider"] == "groq" and meta["used_fallback"])

            _CALLERS["gemini"] = lambda *a, **k: '{"ok": true}'
            data, meta = call_ai_json_meta("gemini", "s", "u")
            check("sin fallback si el primero responde", meta["provider"] == "gemini" and not meta["used_fallback"])

            _CALLERS["gemini"] = lambda *a, **k: "{}"
            _CALLERS["groq"] = lambda *a, **k: '{"insights": []}'
            data, meta = call_ai_json_meta("gemini", "s", "u", required_keys=("insights",))
            check("required_keys fuerza fallback", meta["provider"] == "groq")

            _CALLERS["gemini"] = boom
            _CALLERS["groq"] = boom
            check("todos fallan => AIError", raises(lambda: call_ai_json("gemini", "s", "u")))

            os.environ.pop("GEMINI_API_KEY", None)
            os.environ.pop("GROQ_API_KEY", None)
            os.environ.pop("GROQ_API_KEY_AGENTS", None)
            check("sin keys => AIError", raises(lambda: call_ai_json("gemini", "s", "u")))
        finally:
            _CALLERS.update(real)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print()
    if failures:
        print(f"{len(failures)} prueba(s) fallaron")
        return 1
    print("todas las pruebas offline pasaron")
    return 0


def _ping(provider, scope):
    data, meta = call_ai_json_meta(
        provider,
        "Respondé SOLO con un JSON.",
        'Devolvé exactamente {"ok": true}',
        scope=scope,
        temperature=0,
        timeout=30,
    )
    print("respuesta:", data)
    print("meta:", json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--selftest" in args:
        sys.exit(_selftest())
    if "--ping" in args:
        i = args.index("--ping")
        prov = args[i + 1] if i + 1 < len(args) else "gemini"
        scp = args[args.index("--scope") + 1] if "--scope" in args and args.index("--scope") + 1 < len(args) else None
        sys.exit(_ping(prov, scp))
    print(__doc__)
