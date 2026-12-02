"""
coordinator_agent.py
--------------------
AGENTE COORDINADOR (semanal, sin IA). Convierte lo que dejan los otros
agentes en tareas concretas en socialbot_agent_tasks:

  - recomendaciones del ultimo diagnostico del analista (agent='analyst')
  - estrategias del mes en 'draft' (agent='strategist') -> "aprobar estrategia"
  - problemas de calidad de datos (sin metricas) -> alerta, no contenido

El coordinador NO ejecuta nada: no publica, no cambia horarios, planes ni
precios. Solo escribe filas de tarea para que la agencia las revise.

Autonomia de cada tarea:
  - propose      -> status 'needs_approval' (la agencia decide)
  - alert_only   -> status 'pending' (aviso, no hay nada que aprobar)
  - suggest_only -> status 'pending' (idea informativa: needs_human=false,
                    confianza baja, o contenido sin datos suficientes)

Idempotente: cada tarea lleva source_ref (run_id + indice, o strategy_id);
si ya existe una tarea con ese source_ref no se vuelve a crear.

Uso:
    python scheduler/coordinator_agent.py                     # todos los clientes activos
    python scheduler/coordinator_agent.py --client-id=<uuid>  # uno solo
    python scheduler/coordinator_agent.py --dry-run           # muestra las tareas, no escribe
    python scheduler/coordinator_agent.py --selftest          # offline, sin red ni keys
"""

import json
import sys
from datetime import datetime, timedelta, timezone

AGENT = "coordinator"
ANALYST_MAX_AGE_DAYS = 10
_CONF_PRIORITY = {"alta": 1, "media": 2, "baja": 3}
_NO_DATA_HINTS = ("null", "0.0", "sin datos", "falta de datos", "no hay datos", "no se registra")


def _sb():
    import sb_common
    return sb_common


# ---------------------------------------------------------------------------
# Logica pura (testeable offline)
# ---------------------------------------------------------------------------
def _txt(v, n=300):
    return str(v or "").strip()[:n]


def has_data_gap(analysis, stats=None):
    """True si faltan metricas de verdad (no si solo algunos posts tienen reach null).

    Con stats (los numeros que calculo el analista) se decide por los numeros:
    sin posts con metricas, o sin ningun alcance registrado. Sin stats se cae
    a leer el texto de data_quality del analista (menos fiable: alli aparece
    'reach null' tambien cuando solo faltan algunos posts)."""
    cur = (stats or {}).get("current")
    if isinstance(cur, dict):
        if not cur.get("posts_with_metrics"):
            return True
        # Sin alcance pero con reproducciones (videos de Facebook) no es una
        # brecha de datos: Meta no da alcance para esos posts.
        return cur.get("avg_reach") is None and cur.get("avg_plays") is None
    for line in (analysis or {}).get("data_quality") or []:
        low = str(line).lower()
        if ("alcance" in low or "reach" in low or "score" in low) and \
                any(h in low for h in _NO_DATA_HINTS) and \
                any(w in low for w in ("todos", "ningun", "en cero", "sin datos")):
            return True
    return False


def tasks_from_analysis(client_id, run_id, analysis, stats=None):
    """Una tarea por recomendacion, mas una alerta si faltan datos."""
    tasks = []
    gap = has_data_gap(analysis, stats)
    if gap:
        tasks.append({
            "client_id": client_id, "agent": AGENT, "task_type": "fix_data_quality",
            "title": "Revisar la recoleccion de metricas (alcance/score en cero)",
            "payload": {"data_quality": (analysis.get("data_quality") or [])[:6]},
            "autonomy": "alert_only", "status": "pending", "priority": 1,
            "run_id": run_id, "source_ref": {"run_id": run_id, "kind": "data_gap"},
        })
    for i, rec in enumerate((analysis or {}).get("recommendations") or []):
        action = _txt(rec.get("action"), 200)
        if not action:
            continue
        area = _txt(rec.get("area"), 20) or "otro"
        # Si faltan datos, las recomendaciones de contenido pierden base: quedan
        # como idea informativa, no como algo para aprobar.
        if gap and area != "otro":
            autonomy, status = "suggest_only", "pending"
        elif rec.get("needs_human") is False:
            autonomy, status = "suggest_only", "pending"
        # Confianza baja: idea informativa, no algo para aprobar.
        elif _txt(rec.get("confidence"), 10) == "baja":
            autonomy, status = "suggest_only", "pending"
        else:
            autonomy, status = "propose", "needs_approval"
        tasks.append({
            "client_id": client_id, "agent": AGENT, "task_type": f"recommendation_{area}",
            "title": action,
            "payload": {"area": area, "reason": _txt(rec.get("reason")),
                        "confidence": _txt(rec.get("confidence"), 10),
                        "low_data": gap},
            "autonomy": autonomy, "status": status,
            "priority": _CONF_PRIORITY.get(_txt(rec.get("confidence"), 10), 3),
            "run_id": run_id, "source_ref": {"run_id": run_id, "kind": "recommendation", "idx": i},
        })
    return tasks


def task_from_strategy(client_id, strategy):
    return {
        "client_id": client_id, "agent": AGENT, "task_type": "approve_strategy",
        "title": f"Aprobar estrategia de {strategy.get('period_month')} (v{strategy.get('version')})",
        "payload": {"objective": _txt(strategy.get("objective")), "strategy_id": strategy.get("id")},
        "autonomy": "propose", "status": "needs_approval", "priority": 1,
        "run_id": strategy.get("run_id"),
        "source_ref": {"strategy_id": strategy.get("id"), "kind": "strategy"},
    }


def filter_new(tasks, existing_refs):
    """Descarta tareas cuyo source_ref ya existe."""
    seen = {json.dumps(r, sort_keys=True) for r in existing_refs}
    return [t for t in tasks if json.dumps(t["source_ref"], sort_keys=True) not in seen]


# ---------------------------------------------------------------------------
# Corrida por cliente
# ---------------------------------------------------------------------------
def coordinate_client(client, dry_run=False):
    sb = _sb()
    cid = client["id"]
    name = client.get("name") or cid
    now = datetime.now(timezone.utc)
    tasks = []

    runs = sb.sb_get("socialbot_agent_runs", {
        "client_id": f"eq.{cid}", "agent": "eq.analyst", "status": "eq.ok",
        "select": "id,started_at,output", "order": "started_at.desc", "limit": "1"})
    if runs:
        started = datetime.fromisoformat(runs[0]["started_at"].replace("Z", "+00:00"))
        if now - started <= timedelta(days=ANALYST_MAX_AGE_DAYS):
            out = runs[0].get("output") or {}
            tasks += tasks_from_analysis(cid, runs[0]["id"], out.get("analysis") or {}, out.get("stats"))
        else:
            print(f"  [{name}] diagnostico del analista viejo ({started.date()}), se omite")

    strategies = sb.sb_get("socialbot_strategy", {
        "client_id": f"eq.{cid}", "status": "eq.draft",
        "select": "id,period_month,version,objective,run_id", "order": "created_at.desc", "limit": "1"})
    if strategies:
        tasks.append(task_from_strategy(cid, strategies[0]))

    existing = sb.sb_get("socialbot_agent_tasks", {
        "client_id": f"eq.{cid}", "agent": f"eq.{AGENT}", "select": "source_ref"})
    new = filter_new(tasks, [e.get("source_ref") or {} for e in existing])
    print(f"  [{name}] {len(tasks)} candidatas, {len(new)} nuevas")
    for t in new:
        print(f"     - [{t['autonomy']}] {t['title'][:90]}")
    if new and not dry_run:
        sb.sb_insert("socialbot_agent_tasks", new)
    return len(new)


def run(argv):
    dry = "--dry-run" in argv
    only = next((a.split("=", 1)[1] for a in argv if a.startswith("--client-id=")), None)
    sb = _sb()
    params = {"select": "id,name", "active": "eq.true"}
    if only:
        params["id"] = f"eq.{only}"
    clients = sb.sb_get("socialbot_clients", params)
    total = 0
    for c in clients:
        try:
            total += coordinate_client(c, dry_run=dry)
        except Exception as e:  # un cliente roto no frena a los demas
            print(f"  [{c.get('name')}] ERROR: {e}")
    print(f"Tareas nuevas: {total}{' (dry-run, nada escrito)' if dry else ''}")


# ---------------------------------------------------------------------------
# Autotest offline
# ---------------------------------------------------------------------------
def _selftest():
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("OK   " if cond else "FAIL ") + name)
        ok = ok and cond

    rec = lambda area, nh=True, conf="media": {"area": area, "action": f"hacer {area}", "reason": "r",
                                               "confidence": conf, "needs_human": nh}
    good = {"data_quality": [], "recommendations": [rec("formato"), rec("horario", nh=False, conf="alta")]}
    t = tasks_from_analysis("c1", "r1", good)
    check("2 tareas sin brecha de datos", len(t) == 2)
    check("needs_human -> propose/needs_approval", t[0]["autonomy"] == "propose" and t[0]["status"] == "needs_approval")
    check("needs_human false -> suggest_only/pending", t[1]["autonomy"] == "suggest_only" and t[1]["status"] == "pending")
    check("prioridad por confianza", t[1]["priority"] == 1 and t[0]["priority"] == 2)

    low = tasks_from_analysis("c1", "r0", {"recommendations": [rec("formato", conf="baja"), rec("gancho", conf="alta")]})
    check("confianza baja -> suggest_only/pending", low[0]["autonomy"] == "suggest_only" and low[0]["status"] == "pending")
    check("confianza alta sigue propose", low[1]["autonomy"] == "propose")

    gap = {"data_quality": ["Alcance (reach) es null en todos los posts"],
           "recommendations": [rec("formato"), rec("otro")]}
    t = tasks_from_analysis("c1", "r2", gap)
    check("brecha de datos agrega alerta primero", t[0]["task_type"] == "fix_data_quality" and t[0]["autonomy"] == "alert_only")
    check("contenido con brecha -> suggest_only", t[1]["autonomy"] == "suggest_only")
    check("area 'otro' con brecha sigue propose", t[2]["autonomy"] == "propose")

    ok_stats = {"current": {"posts_with_metrics": 13, "avg_reach": 4.9}}
    partial = {"data_quality": ["Algunos registros de reach son null"], "recommendations": [rec("formato")]}
    t = tasks_from_analysis("c1", "r3", partial, ok_stats)
    check("reach null parcial NO es brecha (con stats)", len(t) == 1 and t[0]["autonomy"] == "propose")
    t = tasks_from_analysis("c1", "r4", partial)
    check("reach null parcial NO es brecha (solo texto)", len(t) == 1)
    empty = {"current": {"posts_with_metrics": 0, "avg_reach": None}}
    check("sin posts con metricas = brecha", has_data_gap({}, empty))
    check("sin alcance = brecha", has_data_gap({}, {"current": {"posts_with_metrics": 5, "avg_reach": None}}))
    check("sin alcance pero con plays (videos FB) NO es brecha", not has_data_gap({}, {"current": {"posts_with_metrics": 5, "avg_reach": None, "avg_plays": 90.0}}))
    check("sin accion se omite", tasks_from_analysis("c", "r", {"recommendations": [{"area": "x"}]}) == [])
    s = task_from_strategy("c1", {"id": "s1", "period_month": "2026-12-01", "version": 1, "objective": "o", "run_id": "r"})
    check("estrategia draft -> needs_approval", s["status"] == "needs_approval" and s["task_type"] == "approve_strategy")
    check("dedup por source_ref", filter_new(t + [s], [t[0]["source_ref"]]) == t[1:] + [s])
    return ok


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(0 if _selftest() else 1)
    run(sys.argv[1:])
