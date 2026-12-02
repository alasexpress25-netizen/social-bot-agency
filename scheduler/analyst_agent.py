"""
analyst_agent.py
----------------
AGENTE ANALISTA (semanal). Por cada cliente activo:

  1. Calcula en Python (determinista, sin IA) las estadisticas de los ultimos
     28 dias vs. los 28 anteriores: score de enganche, alcance, formatos,
     plataformas, dias de la semana, ganchos, leads, engagement rate.
  2. Le pasa a la IA SOLO esos numeros ya calculados (no los datos crudos,
     no nombres ni contactos de leads) y le pide hallazgos y recomendaciones
     en JSON.
  3. Guarda todo en socialbot_agent_runs (agent='analyst', output = stats +
     analisis). El estratega (paso siguiente) lee la ultima corrida 'ok' de
     cada cliente; el coordinador va a convertir las recomendaciones en
     tareas.

El analista NO cambia nada por su cuenta: no toca horarios, planes ni
precios. Solo deja un diagnostico escrito.

Uso:
    python scheduler/analyst_agent.py                     # todos los clientes activos
    python scheduler/analyst_agent.py --client-id=<uuid>  # uno solo
    python scheduler/analyst_agent.py --dry-run           # solo calcula y muestra las stats (sin IA, sin escribir)
    python scheduler/analyst_agent.py --selftest          # offline, sin red ni keys

Proveedor de IA: socialbot_ai_settings.agent_provider (default 'gemini'),
con keys *_AGENTS si existen (ver ai_client.py).
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ai_client import AIError, call_ai_json_meta

WINDOW_DAYS = 28
MIN_POSTS_WITH_METRICS = 3     # menos que esto => no hay base para analizar
MIN_SAMPLES_PER_GROUP = 2      # para comparar formatos / plataformas / dias
AGENT = "analyst"

_WEEKDAYS_ES = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]
_AREAS = {"formato", "pilar", "horario", "gancho", "frecuencia", "leads", "otro"}
_LEVELS_CONF = {"alta", "media", "baja"}
_LEVELS_IMPACT = {"alto", "medio", "bajo"}


# ---------------------------------------------------------------------------
# Supabase (import perezoso: sb_common exige variables de entorno, y el
# autotest tiene que poder correr sin ellas)
# ---------------------------------------------------------------------------
def _sb():
    import sb_common
    return sb_common


# ---------------------------------------------------------------------------
# Utilidades puras
# ---------------------------------------------------------------------------
def _parse_dt(raw):
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def reach_not_applicable(platform, media_type, reach):
    """True si el alcance esta vacio porque la plataforma NO lo ofrece, no porque
    algo fallo: los videos/reels de Paginas de Facebook son nodos 'Video' y Meta
    solo da reproducciones (plays), no alcance unico (ver metrics_collector.py,
    _fetch_facebook_post_insights / _fetch_facebook_video_metrics)."""
    return reach is None and platform == "facebook" and media_type == "video"


def post_score(m):
    """Mismo score de enganche que content_planner.compute_scored_posts()."""
    return (m.get("likes") or 0) + (m.get("comments") or 0) * 2 + (m.get("shares") or 0) * 3


def pct_change(cur, prev):
    if cur is None or prev in (None, 0):
        return None
    return round((cur - prev) / prev * 100, 1)


def _avg(values):
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


def window_summary(items):
    with_m = [i for i in items if i["has_metrics"]]
    return {
        "posts": len(items),
        "posts_with_metrics": len(with_m),
        "avg_score": _avg([i["score"] for i in with_m]),
        "avg_reach": _avg([i["reach"] for i in with_m]),
        "avg_plays": _avg([i.get("plays") for i in with_m]),
        "total_score": sum(i["score"] for i in with_m),
    }


def group_summary(items, key):
    """Promedios por grupo (formato, plataforma, dia), solo grupos con muestra minima."""
    groups = {}
    for i in items:
        if i["has_metrics"]:
            groups.setdefault(key(i), []).append(i)
    out = []
    for name, rows in groups.items():
        if len(rows) < MIN_SAMPLES_PER_GROUP:
            continue
        out.append({
            "group": name,
            "posts": len(rows),
            "avg_score": _avg([r["score"] for r in rows]),
            "avg_reach": _avg([r["reach"] for r in rows]),
            "avg_plays": _avg([r.get("plays") for r in rows]),
        })
    out.sort(key=lambda r: r["avg_score"] or 0, reverse=True)
    return out


def client_tz(client):
    """Zona horaria del cliente (socialbot_clients.timezone), con el mismo default que post_scheduler.py."""
    try:
        return ZoneInfo(client.get("timezone") or "America/Sao_Paulo")
    except Exception:  # noqa: BLE001 - zona invalida => default
        return ZoneInfo("America/Sao_Paulo")


def build_stats(items, now, leads_cur=None, leads_prev=None, hook_ranking=None, engagement=None, tz=None):
    """items: posts publicados en los ultimos 2*WINDOW_DAYS dias, ya unidos a sus metricas.
    tz: zona del cliente; el dia de la semana se calcula SIEMPRE en esa zona,
    sin depender del offset con el que Postgres serialice published_at."""
    def local(dt):
        return dt.astimezone(tz) if tz else dt
    cut = now - timedelta(days=WINDOW_DAYS)
    cur = [i for i in items if i["published_at"] and i["published_at"] >= cut]
    prev = [i for i in items if i["published_at"] and i["published_at"] < cut]
    cur_s, prev_s = window_summary(cur), window_summary(prev)

    ranked = sorted([i for i in cur if i["has_metrics"]], key=lambda i: i["score"], reverse=True)

    def brief(i):
        out = {
            "score": i["score"],
            "reach": i["reach"],
            "format": i["media_type"],
            "platform": i["platform"],
            "weekday": _WEEKDAYS_ES[local(i["published_at"]).weekday()],
            "caption": (i["caption"] or "")[:120],
        }
        if i.get("reach_na"):
            # No aplica (video de Facebook): se informa plays y se saca reach
            # para que no parezca un dato faltante.
            del out["reach"]
            out["plays"] = i.get("plays")
        return out

    stats = {
        "window_days": WINDOW_DAYS,
        "current": cur_s,
        "previous": prev_s,
        "change_pct": {
            "avg_score": pct_change(cur_s["avg_score"], prev_s["avg_score"]),
            "avg_reach": pct_change(cur_s["avg_reach"], prev_s["avg_reach"]),
            "posts": pct_change(cur_s["posts"], prev_s["posts"]),
        },
        "by_format": group_summary(cur, lambda i: i["media_type"]),
        "by_platform": group_summary(cur, lambda i: i["platform"]),
        # Solo dia de la semana (no hora): con 28 dias de datos una franja
        # horaria tendria 1-2 posts, muy poca muestra para comparar.
        "by_weekday": group_summary(cur, lambda i: _WEEKDAYS_ES[local(i["published_at"]).weekday()]),
        "top_posts": [brief(i) for i in ranked[:3]],
        "bottom_posts": [brief(i) for i in ranked[-3:]] if len(ranked) > 3 else [],
        "hook_type_ranking": hook_ranking or [],
        "leads": {
            "current": leads_cur or {"total": 0, "by_status": {}, "interests": []},
            "previous_total": (leads_prev or {}).get("total", 0),
        },
        "engagement_rate": engagement or {},
    }
    if any(i.get("reach_na") for i in cur):
        stats["metric_notes"] = [
            "En Facebook los videos/reels no tienen alcance unico: Meta solo informa reproducciones (plays). "
            "El alcance vacio en esos posts es normal (no es un error tecnico ni de la integracion) y esos posts "
            "se evaluan por plays, no por reach."
        ]
    return stats


def has_enough_data(stats):
    return stats["current"]["posts_with_metrics"] >= MIN_POSTS_WITH_METRICS


# ---------------------------------------------------------------------------
# Lectura de datos
# ---------------------------------------------------------------------------
def posts_query(client_id, since):
    """Parametros de la consulta de posts. Excluye los que el cliente borro en
    Meta (socialbot_posts.deleted_at, lo marca metrics_collector.py): sin esto
    cuentan como 'publicaciones sin alcance' y disparan alertas falsas."""
    return {
        "client_id": f"eq.{client_id}",
        "status": "eq.published",
        "published_at": f"gte.{since}",
        "deleted_at": "is.null",
        "select": "id,caption,published_at,media_type,platform",
        "limit": "1000",
    }


def load_items(client_id, now):
    sb = _sb()
    since = (now - timedelta(days=WINDOW_DAYS * 2)).isoformat()
    posts = sb.sb_get("socialbot_posts", posts_query(client_id, since))
    metrics = {}
    ids = [p["id"] for p in posts]
    for start in range(0, len(ids), 100):  # una consulta por tanda, no una por post
        chunk = ids[start:start + 100]
        rows = sb.sb_get("socialbot_post_metrics", {
            "post_id": f"in.({','.join(chunk)})",
            "select": "post_id,likes,comments,shares,reach,plays",
        })
        for r in rows:
            metrics[r["post_id"]] = r
    items = []
    for p in posts:
        m = metrics.get(p["id"])
        reach = (m or {}).get("reach")
        items.append({
            "id": p["id"],
            "caption": p.get("caption"),
            "published_at": _parse_dt(p.get("published_at")),
            "media_type": p.get("media_type") or "sin_dato",
            "platform": p.get("platform") or "sin_dato",
            "has_metrics": m is not None,
            "score": post_score(m) if m else 0,
            "reach": reach,
            "plays": (m or {}).get("plays"),
            "reach_na": m is not None and reach_not_applicable(p.get("platform"), p.get("media_type"), reach),
        })
    return items


def load_leads(client_id, now):
    """Solo conteos e intereses: nada de nombres ni contactos (no van a la IA)."""
    sb = _sb()
    start_cur = (now - timedelta(days=WINDOW_DAYS)).isoformat()
    start_prev = (now - timedelta(days=WINDOW_DAYS * 2)).isoformat()
    rows = sb.sb_get("socialbot_leads", {
        "client_id": f"eq.{client_id}",
        "created_at": f"gte.{start_prev}",
        "select": "created_at,status,interest",
        "limit": "1000",
    })
    cur, prev_total = {"total": 0, "by_status": {}, "interests": []}, 0
    for r in rows:
        if (r.get("created_at") or "") >= start_cur:
            cur["total"] += 1
            cur["by_status"][r["status"]] = cur["by_status"].get(r["status"], 0) + 1
            if r.get("interest") and len(cur["interests"]) < 8:
                cur["interests"].append(r["interest"][:60])
        else:
            prev_total += 1
    return cur, {"total": prev_total}


def load_hook_ranking(client_id):
    try:
        rows = _sb().sb_get("socialbot_hook_type_ranking", {
            "client_id": f"eq.{client_id}",
            "select": "hook_type,avg_score,sample_size",
            "order": "avg_score.desc",
            "limit": "6",
        })
        return [{"hook_type": r["hook_type"], "avg_score": round(r["avg_score"], 1), "n": r["sample_size"]} for r in rows]
    except Exception:  # noqa: BLE001 - tabla no versionada en migraciones; si falta, se sigue sin ella
        return []


def load_engagement(client_id):
    try:
        rows = _sb().sb_get("socialbot_engagement_snapshots", {
            "client_id": f"eq.{client_id}",
            "select": "snapshot_date,engagement_rate",
            "order": "snapshot_date.desc",
            "limit": "40",
        })
    except Exception:  # noqa: BLE001
        return {}
    rows = [r for r in rows if r.get("engagement_rate") is not None]
    if not rows:
        return {}
    latest = rows[0]
    older = [r for r in rows if r["snapshot_date"] <= (_parse_dt(latest["snapshot_date"] + "T00:00:00+00:00") - timedelta(days=WINDOW_DAYS)).date().isoformat()]
    out = {"latest": float(latest["engagement_rate"]), "latest_date": latest["snapshot_date"]}
    if older:
        out["about_28_days_ago"] = float(older[0]["engagement_rate"])
    return out


# ---------------------------------------------------------------------------
# IA: interpreta numeros ya calculados
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """Sos el ANALISTA de una agencia de marketing en redes sociales. Recibis estadisticas ya calculadas de UN cliente (ultimos 28 dias vs. los 28 anteriores) y devolves un diagnostico breve y util para el equipo de la agencia.

Reglas estrictas:
- Usa SOLO los numeros que aparecen en los datos. No inventes cifras, benchmarks del sector ni causas que los datos no muestran.
- Si una muestra es chica (pocos posts por grupo), decilo y baja la confianza. Correlacion no es causa: usa "parece" / "los datos sugieren".
- Cada hallazgo cita su evidencia (campo y valor, ej. "by_format.video.avg_score=84").
- Las recomendaciones son sugerencias para un humano: nunca propongas cambiar precios, contratar pauta paga ni tocar horarios automaticamente; si lo ves relevante, sugerilo con needs_human=true.
- Si los datos son insuficientes para algo, ponelo en data_quality en vez de adivinar.
- Si hay "metric_notes", son limitaciones ESPERADAS de la plataforma: no las reportes como problema en data_quality ni recomiendes auditar la integracion tecnica por eso. En esos posts evalua por plays en vez de reach.
- Responde en espanol rioplatense, claro y sin relleno.

Responde SOLO con un JSON con esta forma exacta:
{
  "summary": "maximo 3 oraciones",
  "findings": [{"title": "...", "detail": "...", "evidence": ["campo=valor"], "impact": "alto|medio|bajo"}],
  "recommendations": [{"action": "...", "area": "formato|pilar|horario|gancho|frecuencia|leads|otro", "reason": "...", "confidence": "alta|media|baja", "needs_human": true}],
  "data_quality": ["limitaciones de los datos"]
}
Maximo 5 hallazgos y 6 recomendaciones."""


def build_user_prompt(client_name, topics, stats):
    return (
        f"Cliente: {client_name}\n"
        f"Temas del cliente: {topics or 'sin dato'}\n\n"
        "Estadisticas (JSON):\n" + json.dumps(stats, ensure_ascii=False)
    )


def _txt(v, n):
    return str(v).strip()[:n] if v is not None else ""


def sanitize_analysis(data):
    """Normaliza lo que devuelve la IA para guardar siempre la misma forma."""
    if not isinstance(data, dict):
        raise AIError("el analisis no es un objeto JSON")
    findings = []
    for f in (data.get("findings") or [])[:5]:
        if not isinstance(f, dict) or not f.get("title"):
            continue
        findings.append({
            "title": _txt(f.get("title"), 140),
            "detail": _txt(f.get("detail"), 600),
            "evidence": [_txt(e, 120) for e in (f.get("evidence") or [])[:5]] if isinstance(f.get("evidence"), list) else [],
            "impact": f.get("impact") if f.get("impact") in _LEVELS_IMPACT else "medio",
        })
    recs = []
    for r in (data.get("recommendations") or [])[:6]:
        if not isinstance(r, dict) or not r.get("action"):
            continue
        recs.append({
            "action": _txt(r.get("action"), 300),
            "area": r.get("area") if r.get("area") in _AREAS else "otro",
            "reason": _txt(r.get("reason"), 400),
            "confidence": r.get("confidence") if r.get("confidence") in _LEVELS_CONF else "baja",
            "needs_human": bool(r.get("needs_human", True)),
        })
    return {
        "summary": _txt(data.get("summary"), 600),
        "findings": findings,
        "recommendations": recs,
        "data_quality": [_txt(d, 200) for d in (data.get("data_quality") or [])[:5]] if isinstance(data.get("data_quality"), list) else [],
    }


# ---------------------------------------------------------------------------
# Corrida por cliente (con registro en socialbot_agent_runs)
# ---------------------------------------------------------------------------
def analyze_client(client, dry_run=False):
    sb = _sb()
    now = datetime.now(timezone.utc)
    cid, name = client["id"], client.get("name") or client["id"]

    items = load_items(cid, now)
    leads_cur, leads_prev = load_leads(cid, now)
    stats = build_stats(items, now, leads_cur, leads_prev, load_hook_ranking(cid), load_engagement(cid), tz=client_tz(client))

    if dry_run:
        print(f"\n=== {name} ===")
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        print(f"-> datos suficientes: {has_enough_data(stats)}")
        return

    input_summary = {
        "window_days": WINDOW_DAYS,
        "posts_current": stats["current"]["posts"],
        "posts_with_metrics": stats["current"]["posts_with_metrics"],
        "leads_current": stats["leads"]["current"]["total"],
    }

    if not has_enough_data(stats):
        sb.sb_insert("socialbot_agent_runs", {
            "client_id": cid, "agent": AGENT, "status": "skipped",
            "input_summary": input_summary,
            "output": {"reason": f"menos de {MIN_POSTS_WITH_METRICS} posts con metricas en {WINDOW_DAYS} dias"},
            "finished_at": now.isoformat(),
        })
        print(f"Cliente {name}: datos insuficientes, se omite.")
        return

    run = sb.sb_insert("socialbot_agent_runs", {
        "client_id": cid, "agent": AGENT, "status": "running", "input_summary": input_summary,
    })[0]
    run_id = run["id"]

    try:
        ai_rows = sb.sb_get("socialbot_ai_settings", {"client_id": f"eq.{cid}", "select": "agent_provider,topics", "limit": "1"})
        ai = ai_rows[0] if ai_rows else {}
        provider = ai.get("agent_provider") or "gemini"

        data, meta = call_ai_json_meta(
            provider, SYSTEM_PROMPT, build_user_prompt(name, ai.get("topics"), stats),
            scope="AGENTS", temperature=0.3, max_tokens=8000,
            required_keys=("summary", "findings", "recommendations"),
        )
        analysis = sanitize_analysis(data)
    except Exception as e:  # noqa: BLE001
        sb.sb_update("socialbot_agent_runs", {"id": f"eq.{run_id}"}, {
            "status": "error", "error": str(e)[:500], "finished_at": datetime.now(timezone.utc).isoformat(),
        })
        print(f"Cliente {name}: ERROR del analista: {e}")
        return

    sb.sb_update("socialbot_agent_runs", {"id": f"eq.{run_id}"}, {
        "status": "ok",
        "requested_provider": meta["requested"],
        "provider": meta["provider"],
        "model": meta["model"],
        "used_fallback": meta["used_fallback"],
        "latency_ms": meta["latency_ms"],
        "output": {"stats": stats, "analysis": analysis},
        "finished_at": datetime.now(timezone.utc).isoformat(),
    })
    print(f"Cliente {name}: analisis guardado ({meta['provider']}, {len(analysis['recommendations'])} recomendaciones).")


def run(argv):
    dry = "--dry-run" in argv
    client_id = next((a.split("=", 1)[1].strip() for a in argv if a.startswith("--client-id=")), None)
    sb = _sb()
    params = {"id": f"eq.{client_id}"} if client_id else {"active": "eq.true"}
    clients = sb.sb_get("socialbot_clients", params)
    print(f"Analista: {len(clients)} cliente(s){' (dry-run)' if dry else ''}.")
    for c in clients:
        try:
            analyze_client(c, dry_run=dry)
        except Exception as e:  # noqa: BLE001 - un cliente roto no frena a los demas
            print(f"ERROR analizando cliente {c.get('id')}: {e}")


# ---------------------------------------------------------------------------
# Autotest offline
# ---------------------------------------------------------------------------
def _selftest():
    failures = []

    def check(name, cond):
        print(("  ok   " if cond else "  FAIL ") + name)
        if not cond:
            failures.append(name)

    now = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)

    def item(days_ago, media, score, reach, platform="instagram", metrics=True):
        return {"id": "x", "caption": "c", "published_at": now - timedelta(days=days_ago),
                "media_type": media, "platform": platform, "has_metrics": metrics,
                "score": score, "reach": reach}

    items = [
        item(2, "video", 100, 1000), item(5, "video", 80, 800), item(9, "image", 20, 300),
        item(12, "image", 30, 400), item(15, "image", 10, 200, metrics=False),
        item(35, "image", 40, 500), item(40, "image", 40, 500),  # ventana anterior
    ]
    s = build_stats(items, now)
    check("ventana actual cuenta 5 posts", s["current"]["posts"] == 5)
    check("solo 4 con metricas", s["current"]["posts_with_metrics"] == 4)
    check("avg_score actual = 57.5", s["current"]["avg_score"] == 57.5)
    check("ventana anterior 2 posts", s["previous"]["posts"] == 2)
    check("cambio avg_score = 43.8%", s["change_pct"]["avg_score"] == 43.8)
    check("video primero por score", s["by_format"][0]["group"] == "video")
    check("top post tiene score 100", s["top_posts"][0]["score"] == 100)
    check("hay datos suficientes", has_enough_data(s))
    mon_utc = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)  # lunes 01:00 UTC = domingo 22:00 en Brasil
    it = item(0, "image", 50, 100); it["published_at"] = mon_utc
    it2 = dict(it)
    s_utc = build_stats([it, it2, item(1, "image", 5, 5)], mon_utc + timedelta(hours=1))
    s_br = build_stats([it, it2, item(1, "image", 5, 5)], mon_utc + timedelta(hours=1), tz=ZoneInfo("America/Sao_Paulo"))
    check("sin tz: lunes (offset tal cual)", any(g["group"] == "lunes" for g in s_utc["by_weekday"]))
    check("con tz Sao Paulo: domingo", any(g["group"] == "domingo" for g in s_br["by_weekday"]))
    check("client_tz invalida => Sao Paulo", str(client_tz({"timezone": "Mars/Base"})) == "America/Sao_Paulo")
    check("sin datos suficientes", not has_enough_data(build_stats(items[:2], now)))
    check("pct_change con 0 => None", pct_change(5, 0) is None)
    check("post_score pondera", post_score({"likes": 1, "comments": 1, "shares": 1}) == 6)
    check("video de Facebook sin reach: no aplica", reach_not_applicable("facebook", "video", None))
    check("imagen de Facebook sin reach: SI es dato faltante", not reach_not_applicable("facebook", "image", None))
    check("reel de Instagram sin reach: SI es dato faltante", not reach_not_applicable("instagram", "video", None))
    check("video de Facebook CON reach: no aplica no corresponde", not reach_not_applicable("facebook", "video", 5))
    fbv = item(1, "video", 10, None, platform="facebook"); fbv["reach_na"] = True; fbv["plays"] = 120
    fbv2 = item(2, "video", 20, None, platform="facebook"); fbv2["reach_na"] = True; fbv2["plays"] = 80
    ig = item(3, "image", 30, 400); ig["plays"] = None
    sn = build_stats([fbv, fbv2, ig], now)
    check("avg_reach ignora los que no aplican", sn["current"]["avg_reach"] == 400.0)
    check("avg_plays se calcula", sn["current"]["avg_plays"] == 100.0)
    check("metric_notes aparece con videos de FB", bool(sn.get("metric_notes")))
    fb_top = [b for b in sn["top_posts"] if b["platform"] == "facebook"]
    check("brief de video FB: sin reach, con plays", fb_top and "reach" not in fb_top[0] and fb_top[0]["plays"] in (120, 80))
    check("sin videos de FB: sin metric_notes", "metric_notes" not in build_stats(items, now))
    q = posts_query("c1", "2026-01-01")
    check("consulta excluye posts borrados", q.get("deleted_at") == "is.null")
    check("consulta sigue filtrando publicados del cliente", q["status"] == "eq.published" and q["client_id"] == "eq.c1")

    raw = {
        "summary": "ok", "findings": [{"title": "t", "detail": "d", "evidence": ["a=1"], "impact": "raro"}, {"detail": "sin titulo"}],
        "recommendations": [{"action": "hacer", "area": "inventada", "confidence": "super"}],
    }
    a = sanitize_analysis(raw)
    check("descarta hallazgo sin titulo", len(a["findings"]) == 1)
    check("impact invalido => medio", a["findings"][0]["impact"] == "medio")
    check("area invalida => otro", a["recommendations"][0]["area"] == "otro")
    check("confidence invalida => baja", a["recommendations"][0]["confidence"] == "baja")
    check("needs_human por defecto True", a["recommendations"][0]["needs_human"] is True)
    try:
        sanitize_analysis([])
        check("lista no es analisis valido", False)
    except AIError:
        check("lista no es analisis valido", True)

    print()
    print(f"{len(failures)} prueba(s) fallaron" if failures else "todas las pruebas offline pasaron")
    return 1 if failures else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        sys.exit(_selftest())
    run(sys.argv[1:])
