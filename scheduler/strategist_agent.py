"""
strategist_agent.py
-------------------
AGENTE ESTRATEGA (mensual). Por cada cliente activo escribe en
socialbot_strategy una estrategia del mes en estado 'draft':

  - objetivo del mes (una frase concreta)
  - peso de cada uno de los 6 pilares de contenido (los mismos que ya usa
    content_planner.py: marketing de confianza)
  - mix de formatos sugerido (informativo: el planner hoy solo genera captions)
  - notas de tono y que evitar este mes
  - fundamento (rationale), citando los datos usados

NUNCA se activa sola: queda en 'draft' hasta que la agencia la apruebe
(principio de la Fase 7: nada de contenido de marca sin aprobacion humana).
content_planner.py solo lee estrategias con status='approved'.

Entradas (todas ya calculadas, nada de datos personales hacia la IA):
  - info del negocio: topics, tone, knowledge_base (socialbot_ai_settings)
  - ultimo diagnostico del analista (socialbot_agent_runs, agent='analyst')
  - demografia de audiencia (top por genero/edad, pais, ciudad)
  - leads de 90 dias: solo conteos e intereses (sin nombres ni contactos)
  - resenas de 90 dias: solo cantidad y promedio (sin texto ni autores)
  - la estrategia aprobada anterior, para dar continuidad

Uso:
    python scheduler/strategist_agent.py                     # todos los clientes activos
    python scheduler/strategist_agent.py --client-id=<uuid>  # uno solo
    python scheduler/strategist_agent.py --force             # nueva version aunque ya haya borrador/aprobada este mes
    python scheduler/strategist_agent.py --dry-run           # muestra las entradas, sin IA ni escrituras
    python scheduler/strategist_agent.py --selftest          # offline

Aprobar una estrategia (migracion 0044):  select socialbot_approve_strategy('<id>');
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ai_client import AIError, call_ai_json_meta

AGENT = "strategist"
AGENT_ANALYST = "analyst"
ANALYST_MAX_AGE_DAYS = 45
LOOKBACK_DAYS = 90

# Los 6 pilares de content_planner.build_prompt(), con clave estable.
PILLARS = {
    "antes_despues": "Antes/después real",
    "proceso": "Proceso / detrás de escena",
    "testimonio": "Testimonio de cliente real",
    "nombrar_miedo": "Nombrar el miedo del mercado",
    "ayuda_comunitaria": "Ayuda comunitaria / aporte real",
    "reversion_riesgo": "Reversión de riesgo",
}
FORMATS = ("reel", "carousel", "image")


def _sb():
    import sb_common
    return sb_common


# ---------------------------------------------------------------------------
# Utilidades puras
# ---------------------------------------------------------------------------
def client_tz(client):
    try:
        return ZoneInfo(client.get("timezone") or "America/Sao_Paulo")
    except Exception:  # noqa: BLE001
        return ZoneInfo("America/Sao_Paulo")


def month_start(now, tz):
    """Primer dia del mes (fecha local del cliente) como 'YYYY-MM-01'."""
    return now.astimezone(tz).date().replace(day=1).isoformat()


def _txt(v, n):
    return str(v).strip()[:n] if v is not None else ""


def _normalize_weights(weights):
    """Enteros >= 0 que suman exactamente 100 (el resto va al mayor)."""
    total = sum(weights)
    if total <= 0:
        return None
    scaled = [round(w * 100 / total) for w in weights]
    diff = 100 - sum(scaled)
    scaled[scaled.index(max(scaled))] += diff
    return scaled


def sanitize_strategy(data):
    """Valida y normaliza lo que devuelve la IA. Lanza AIError si no es usable."""
    if not isinstance(data, dict):
        raise AIError("la estrategia no es un objeto JSON")

    objective = _txt(data.get("objective"), 300)
    if not objective:
        raise AIError("la estrategia no trae objetivo")

    raw = data.get("pillars")
    seen, keys, weights = set(), [], []
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict):
            continue
        key = p.get("key")
        try:
            w = float(p.get("weight"))
        except (TypeError, ValueError):
            continue
        if key in PILLARS and key not in seen and w > 0:
            seen.add(key)
            keys.append(key)
            weights.append(w)
    norm = _normalize_weights(weights)
    if not norm:
        raise AIError("la estrategia no trae pilares validos")
    pillars = [{"key": k, "name": PILLARS[k], "weight": w} for k, w in zip(keys, norm)]
    pillars.sort(key=lambda p: p["weight"], reverse=True)

    fm_raw = data.get("format_mix") if isinstance(data.get("format_mix"), dict) else {}
    fm_keys = [k for k in FORMATS if isinstance(fm_raw.get(k), (int, float)) and fm_raw[k] > 0]
    fm_norm = _normalize_weights([fm_raw[k] for k in fm_keys]) if fm_keys else None
    format_mix = dict(zip(fm_keys, fm_norm)) if fm_norm else {}

    avoid = [_txt(a, 200) for a in data.get("avoid", [])[:6] if _txt(a, 200)] if isinstance(data.get("avoid"), list) else []
    dq = [_txt(d, 200) for d in data.get("data_quality", [])[:5] if _txt(d, 200)] if isinstance(data.get("data_quality"), list) else []

    return {
        "objective": objective,
        "pillars": pillars,
        "format_mix": format_mix,
        "tone_notes": _txt(data.get("tone_notes"), 500),
        "avoid": avoid,
        "rationale": _txt(data.get("rationale"), 1200),
        "data_quality": dq,
    }


# ---------------------------------------------------------------------------
# Lectura de datos
# ---------------------------------------------------------------------------
def load_ai_settings(client_id):
    rows = _sb().sb_get("socialbot_ai_settings", {
        "client_id": f"eq.{client_id}",
        "select": "agent_provider,topics,tone,knowledge_base,reply_language",
        "limit": "1",
    })
    return rows[0] if rows else {}


def load_analyst(client_id, now):
    rows = _sb().sb_get("socialbot_agent_runs", {
        "client_id": f"eq.{client_id}", "agent": f"eq.{AGENT_ANALYST}", "status": "eq.ok",
        "started_at": f"gte.{(now - timedelta(days=ANALYST_MAX_AGE_DAYS)).isoformat()}",
        "order": "started_at.desc", "limit": "1",
        "select": "id,started_at,output",
    })
    if not rows or not isinstance(rows[0].get("output"), dict):
        return None
    out = rows[0]["output"]
    return {"run_id": rows[0]["id"], "started_at": rows[0]["started_at"],
            "analysis": out.get("analysis"), "stats": out.get("stats")}



def load_audience(client_id):
    sb = _sb()
    # Solo el id de la cuenta: la tabla tiene tokens de Meta que NUNCA deben leerse aca.
    accts = sb.sb_get("socialbot_social_accounts", {"client_id": f"eq.{client_id}", "select": "id"})
    ids = [a["id"] for a in accts]
    if not ids:
        return {}
    rows = sb.sb_get("socialbot_audience_demographics", {
        "social_account_id": f"in.({','.join(ids)})",
        "select": "breakdown_type,breakdown_key,value", "limit": "2000",
    })
    agg = {}
    for r in rows:
        k = (r["breakdown_type"], r["breakdown_key"])
        agg[k] = agg.get(k, 0) + float(r["value"])
    out = {}
    for btype in ("gender_age", "country", "city"):
        top = sorted(((k[1], v) for k, v in agg.items() if k[0] == btype), key=lambda x: x[1], reverse=True)[:5]
        if top:
            out[btype] = [{"key": k, "value": round(v, 1)} for k, v in top]
    return out


def load_leads(client_id, now):
    rows = _sb().sb_get("socialbot_leads", {
        "client_id": f"eq.{client_id}",
        "created_at": f"gte.{(now - timedelta(days=LOOKBACK_DAYS)).isoformat()}",
        "select": "status,interest", "limit": "1000",
    })
    by_status, interests = {}, []
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        i = (r.get("interest") or "").strip()[:60]
        if i and i.lower() not in [x.lower() for x in interests] and len(interests) < 15:
            interests.append(i)
    return {"days": LOOKBACK_DAYS, "total": len(rows), "by_status": by_status, "interests": interests}


def load_reviews(client_id, now):
    try:
        rows = _sb().sb_get("socialbot_reviews", {
            "client_id": f"eq.{client_id}",
            "review_created_at": f"gte.{(now - timedelta(days=LOOKBACK_DAYS)).isoformat()}",
            "select": "rating", "limit": "1000",
        })
    except Exception:  # noqa: BLE001
        return {}
    ratings = [r["rating"] for r in rows if r.get("rating") is not None]
    return {"days": LOOKBACK_DAYS, "count": len(ratings),
            "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None}


def load_previous_strategy(client_id, this_month):
    rows = _sb().sb_get("socialbot_strategy", {
        "client_id": f"eq.{client_id}", "status": "eq.approved", "period_month": f"lt.{this_month}",
        "order": "period_month.desc", "limit": "1",
        "select": "period_month,objective,pillars,format_mix,tone_notes,avoid",
    })
    return rows[0] if rows else None


def gather_inputs(client, now):
    cid = client["id"]
    tz = client_tz(client)
    this_month = month_start(now, tz)
    ai = load_ai_settings(cid)
    kb = (ai.get("knowledge_base") or "").strip()
    return {
        "client_name": client.get("name") or cid,
        "period_month": this_month,
        "business": {
            "topics": ai.get("topics"),
            "tone": ai.get("tone"),
            "knowledge_base": kb[:4000] or None,
        },
        "analyst": load_analyst(cid, now),
        "audience": load_audience(cid),
        "leads": load_leads(cid, now),
        "reviews": load_reviews(cid, now),
        "previous_strategy": load_previous_strategy(cid, this_month),
    }, ai


def has_business_info(inputs):
    b = inputs["business"]
    return bool((b.get("topics") or "").strip() or b.get("knowledge_base"))


# ---------------------------------------------------------------------------
# IA
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """Sos el ESTRATEGA de una agencia de marketing que trabaja con la filosofia del 'marketing de confianza' organico: en mercados con mucha oferta trucha, quien ve un post no piensa '¿me sirve?' sino '¿me van a estafar?', y solo la prueba verificable revierte eso. Instagram y Facebook son vidriera de entretenimiento, no de venta directa: cada post acumula la confianza para que la persona de un primer paso chico (comentar una palabra clave, escribir). No se propone pauta paga como solucion.

Tu trabajo: definir la estrategia de UN mes para UN cliente, a partir de los datos que recibis (ya calculados).

REGLAS DURAS:
- Usa SOLO informacion presente en los datos. NUNCA inventes precios, promociones, horarios, testimonios, cifras, resultados ni datos del negocio. Si falta informacion, decilo en data_quality en vez de suponer.
- Los datos del analista pueden tener muestra chica: no sobreinterpretes. Correlacion no es causa.
- El objetivo tiene que ser concreto y alcanzable con contenido organico (ej. mas consultas por comentarios/DM, mas confianza en un servicio puntual), sin prometer ventas ni cifras que los datos no respalden.
- Repartis pesos entre estos pilares (clave exacta): antes_despues, proceso, testimonio, nombrar_miedo, ayuda_comunitaria, reversion_riesgo. No uses el pilar 'testimonio' con peso alto si no hay resenas ni evidencia de testimonios disponibles; no uses 'antes_despues' alto si el negocio no tiene ese tipo de resultado visible segun su informacion.
- Si hay estrategia anterior, da continuidad: cambia lo que los datos justifican y mantene lo que no.
- 'avoid' son cosas concretas a NO hacer este mes (ej. un gancho que rindio mal), no generalidades.
- Respondé en español rioplatense, claro y sin relleno.

Responde SOLO con un JSON de esta forma exacta:
{
  "objective": "una frase concreta",
  "pillars": [{"key": "proceso", "weight": 30}],
  "format_mix": {"reel": 50, "carousel": 30, "image": 20},
  "tone_notes": "indicaciones de tono para este mes, en 1-3 frases",
  "avoid": ["cosa concreta a evitar"],
  "rationale": "maximo 5 oraciones, citando los datos que justifican las decisiones",
  "data_quality": ["limitaciones de los datos que condicionan la estrategia"]
}
Los pesos de pilares suman 100 y los del mix de formatos tambien."""


def build_user_prompt(inputs):
    return (
        f"Cliente: {inputs['client_name']}\nMes a planificar: {inputs['period_month']}\n\n"
        "Datos (JSON). En 'audience' los valores son pesos relativos: usalos para ordenar, no cites cifras exactas.\n"
        + json.dumps({k: v for k, v in inputs.items() if k not in ("client_name", "period_month")},
                     ensure_ascii=False, default=str)
    )


# ---------------------------------------------------------------------------
# Corrida por cliente
# ---------------------------------------------------------------------------
def strategize_client(client, force=False, dry_run=False):
    sb = _sb()
    now = datetime.now(timezone.utc)
    cid = client["id"]
    name = client.get("name") or cid

    inputs, ai = gather_inputs(client, now)
    month = inputs["period_month"]

    if dry_run:
        print(f"\n=== {name} ({month}) ===")
        print(json.dumps(inputs, ensure_ascii=False, indent=2, default=str))
        print(f"-> info del negocio suficiente: {has_business_info(inputs)} | analisis reciente: {bool(inputs['analyst'])}")
        return

    input_summary = {
        "period_month": month,
        "has_analysis": bool(inputs["analyst"]),
        "analyst_run_id": (inputs["analyst"] or {}).get("run_id"),
        "leads": inputs["leads"]["total"],
        "reviews": (inputs["reviews"] or {}).get("count", 0),
        "has_audience": bool(inputs["audience"]),
        "has_previous_strategy": bool(inputs["previous_strategy"]),
    }

    if not force:
        existing = sb.sb_get("socialbot_strategy", {
            "client_id": f"eq.{cid}", "period_month": f"eq.{month}",
            "status": "in.(draft,approved)", "limit": "1", "select": "id",
        })
        if existing:
            print(f"Cliente {name}: ya hay una estrategia (borrador o aprobada) para {month}, se salta (usar --force para otra version).")
            return

    if not has_business_info(inputs):
        sb.sb_insert("socialbot_agent_runs", {
            "client_id": cid, "agent": AGENT, "status": "skipped", "input_summary": input_summary,
            "output": {"reason": "el cliente no tiene topics ni knowledge_base cargados: no hay base real para una estrategia"},
            "finished_at": now.isoformat(),
        })
        print(f"Cliente {name}: sin informacion del negocio (topics/knowledge_base), se omite.")
        return

    run_id = sb.sb_insert("socialbot_agent_runs", {
        "client_id": cid, "agent": AGENT, "status": "running", "input_summary": input_summary,
    })[0]["id"]

    try:
        data, meta = call_ai_json_meta(
            ai.get("agent_provider") or "gemini", SYSTEM_PROMPT, build_user_prompt(inputs),
            scope="AGENTS", temperature=0.4, max_tokens=2500,
            required_keys=("objective", "pillars"),
        )
        strategy = sanitize_strategy(data)

        last = sb.sb_get("socialbot_strategy", {
            "client_id": f"eq.{cid}", "period_month": f"eq.{month}",
            "order": "version.desc", "limit": "1", "select": "version",
        })
        version = (last[0]["version"] + 1) if last else 1

        row = sb.sb_insert("socialbot_strategy", {
            "client_id": cid, "period_month": month, "version": version, "status": "draft",
            "objective": strategy["objective"], "pillars": strategy["pillars"],
            "format_mix": strategy["format_mix"], "tone_notes": strategy["tone_notes"] or None,
            "avoid": strategy["avoid"], "rationale": strategy["rationale"] or None,
            "source_inputs": {**input_summary, "data_quality": strategy["data_quality"]},
            "run_id": run_id,
        })[0]
    except Exception as e:  # noqa: BLE001
        sb.sb_update("socialbot_agent_runs", {"id": f"eq.{run_id}"}, {
            "status": "error", "error": str(e)[:500], "finished_at": datetime.now(timezone.utc).isoformat(),
        })
        print(f"Cliente {name}: ERROR del estratega: {e}")
        return

    sb.sb_update("socialbot_agent_runs", {"id": f"eq.{run_id}"}, {
        "status": "ok", "requested_provider": meta["requested"], "provider": meta["provider"],
        "model": meta["model"], "used_fallback": meta["used_fallback"], "latency_ms": meta["latency_ms"],
        "output": {"strategy_id": row["id"], "version": version, "data_quality": strategy["data_quality"]},
        "finished_at": datetime.now(timezone.utc).isoformat(),
    })
    print(f"Cliente {name}: estrategia {month} v{version} guardada como BORRADOR ({meta['provider']}). Pendiente de aprobacion.")


def run(argv):
    dry = "--dry-run" in argv
    force = "--force" in argv
    client_id = next((a.split("=", 1)[1].strip() for a in argv if a.startswith("--client-id=")), None)
    sb = _sb()
    clients = sb.sb_get("socialbot_clients", {"id": f"eq.{client_id}"} if client_id else {"active": "eq.true"})
    print(f"Estratega: {len(clients)} cliente(s){' (dry-run)' if dry else ''}.")
    for c in clients:
        try:
            strategize_client(c, force=force, dry_run=dry)
        except Exception as e:  # noqa: BLE001
            print(f"ERROR en estrategia del cliente {c.get('id')}: {e}")


# ---------------------------------------------------------------------------
# Autotest offline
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

    s = sanitize_strategy({
        "objective": "Mas consultas por comentarios",
        "pillars": [{"key": "proceso", "weight": 50}, {"key": "testimonio", "weight": 25},
                    {"key": "proceso", "weight": 99}, {"key": "inventado", "weight": 10},
                    {"key": "nombrar_miedo", "weight": "x"}, {"key": "reversion_riesgo", "weight": 25}],
        "format_mix": {"reel": 3, "carousel": 1, "image": 0, "story": 5},
        "avoid": ["a", "", "b"],
    })
    check("pesos suman 100", sum(p["weight"] for p in s["pillars"]) == 100)
    check("descarta clave inventada y repetida", [p["key"] for p in s["pillars"]] == ["proceso", "testimonio", "reversion_riesgo"] or
          sorted(p["key"] for p in s["pillars"]) == ["proceso", "reversion_riesgo", "testimonio"])
    check("ordena por peso desc", s["pillars"][0]["key"] == "proceso" and s["pillars"][0]["weight"] == 50)
    check("agrega nombre legible", s["pillars"][0]["name"] == PILLARS["proceso"])
    check("mix suma 100 y solo formatos validos", sum(s["format_mix"].values()) == 100 and set(s["format_mix"]) == {"reel", "carousel"})
    check("avoid sin vacios", s["avoid"] == ["a", "b"])
    check("sin objetivo => AIError", raises(lambda: sanitize_strategy({"pillars": [{"key": "proceso", "weight": 1}]})))
    check("sin pilares validos => AIError", raises(lambda: sanitize_strategy({"objective": "x", "pillars": [{"key": "zzz", "weight": 5}]})))
    check("no es dict => AIError", raises(lambda: sanitize_strategy([])))
    check("mix ausente => {}", sanitize_strategy({"objective": "x", "pillars": [{"key": "proceso", "weight": 1}]})["format_mix"] == {})
    n = _normalize_weights([1, 1, 1])
    check("normaliza 1/1/1 a 100", sum(n) == 100)

    # mes en zona del cliente: 1 dic 02:00 UTC sigue siendo 30 nov en Brasil
    now = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    check("mes segun zona del cliente", month_start(now, ZoneInfo("America/Sao_Paulo")) == "2026-11-01")
    check("mes en UTC", month_start(now, ZoneInfo("UTC")) == "2026-12-01")
    check("zona invalida => Sao Paulo", str(client_tz({"timezone": "Mars/Base"})) == "America/Sao_Paulo")

    check("sin info del negocio", not has_business_info({"business": {"topics": " ", "knowledge_base": None}}))
    check("con topics", has_business_info({"business": {"topics": "unhas", "knowledge_base": None}}))

    print()
    print(f"{len(failures)} prueba(s) fallaron" if failures else "todas las pruebas offline pasaron")
    return 1 if failures else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        sys.exit(_selftest())
    run(sys.argv[1:])
