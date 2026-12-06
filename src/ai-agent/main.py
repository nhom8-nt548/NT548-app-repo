"""AI Agent RCA - NT548 Nhom 8 (LLM: Llama qua Groq).
Nhan webhook Alertmanager -> lay metric (Prometheus), span loi (Tempo), log loi (Loki)
-> LLM tom tat nguyen nhan goc -> gui Slack."""
import logging
import os
import time
from datetime import datetime, timezone

import httpx
from fastapi import BackgroundTasks, FastAPI, Request

PROM = os.getenv("PROMETHEUS_URL", "http://kps-prometheus.monitoring.svc.cluster.local:9090")
LOKI = os.getenv("LOKI_URL", "http://loki-gateway.monitoring.svc.cluster.local")
TEMPO = os.getenv("TEMPO_URL", "http://tempo.monitoring.svc.cluster.local:3200")
def _secret(name: str) -> str:
    """Doc khoa tu file Secret duoc mount; neu khong co thi dung bien moi truong."""
    try:
        with open(f"/etc/ai-agent-secrets/{name}") as f:
            return f.read().strip()
    except OSError:
        return os.getenv(name, "")


LLM_KEY = _secret("LLM_API_KEY")
LLM_URL = os.getenv("LLM_URL", "https://api.groq.com/openai/v1/chat/completions")
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-120b")
SLACK = _secret("SLACK_WEBHOOK")
WINDOW = int(os.getenv("WINDOW_MINUTES", "10"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ai-agent")
def to_slack(t):
    import re
    out, tbl = [], []
    def flush():
        if tbl:
            out.append("```\n" + "\n".join(tbl) + "\n```")
            tbl.clear()
    for ln in t.split("\n"):
        if ln.strip().startswith("|"):
            if re.fullmatch(r"\|[\s:\-|]+\|?", ln.strip()):
                continue
            tbl.append(ln.replace("**", "").replace("`", ""))
            continue
        flush()
        ln = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", ln)
        ln = re.sub(r"\*\*(.+?)\*\*", r"*\1*", ln)
        out.append(ln)
    flush()
    return "\n".join(out)


logging.getLogger("httpx").setLevel(logging.WARNING)
app = FastAPI(title="NT548 AI Agent")
LAST = {}


def to_ts(s):
    try:
        return datetime.fromisoformat(s[:19]).replace(tzinfo=timezone.utc).timestamp()
    except (ValueError, TypeError):
        return time.time()


def target(labels):
    ns = labels.get("k8s_namespace_name") or labels.get("namespace") or "staging"
    pod = labels.get("pod", "")
    if pod:
        svc = pod.rsplit("-", 2)[0]
    elif labels.get("alertname", "").startswith("Frontend"):
        svc = "frontend"
    else:
        svc = labels.get("service_name", "")
    return ns, svc


async def prom_errors(c, ns):
    q = ('sort_desc(sum by (service_name, span_name) (rate(traces_span_metrics_calls_total'
         f'{{k8s_namespace_name="{ns}", status_code="STATUS_CODE_ERROR"}}[5m])))')
    r = await c.get(f"{PROM}/api/v1/query", params={"query": q})
    r.raise_for_status()
    rows = [x for x in r.json()["data"]["result"] if float(x["value"][1]) > 0][:8]
    return [f'{x["metric"].get("service_name")} | {x["metric"].get("span_name")} | '
            f'{float(x["value"][1]):.2f} loi/giay' for x in rows]


async def loki_logs(c, ns, start, end):
    q = f'{{namespace="{ns}"}} |~ "(?i)(error|exception|fail|refused|timeout|unavailable)"'
    r = await c.get(f"{LOKI}/loki/api/v1/query_range", params={
        "query": q, "start": int(start * 1e9), "end": int(end * 1e9),
        "limit": 40, "direction": "backward"})
    r.raise_for_status()
    out = []
    for s in r.json()["data"]["result"]:
        name = s["stream"].get("app") or s["stream"].get("container", "?")
        out += [f"[{name}] {line[:300]}" for _, line in s["values"]]
    return out[:40]


def attr(attrs, key):
    for a in attrs or []:
        if a.get("key") == key and a.get("value"):
            return next(iter(a["value"].values()))
    return None


async def tempo_errors(c, ns, start, end):
    q = f'{{ resource.k8s.namespace.name = "{ns}" && status = error }}'
    r = await c.get(f"{TEMPO}/api/search", params={"q": q, "start": int(start), "end": int(end), "limit": 5})
    r.raise_for_status()
    out = []
    for t in r.json().get("traces", [])[:3]:
        tid = t["traceID"]
        d = (await c.get(f"{TEMPO}/api/traces/{tid}")).json()
        batches = d.get("batches") or d.get("resourceSpans") or d.get("trace", {}).get("resourceSpans", [])
        for b in batches:
            svc = attr(b.get("resource", {}).get("attributes"), "service.name")
            for ss in b.get("scopeSpans") or b.get("instrumentationLibrarySpans") or []:
                for sp in ss.get("spans", []):
                    st = sp.get("status", {})
                    if st.get("code") in ("STATUS_CODE_ERROR", 2):
                        out.append(f"trace {tid[:8]} | {svc} | {sp.get('name')} | {st.get('message', '')[:200]}")
    return out[:20]


async def ask_llm(c, ctx):
    """Goi Llama qua Groq (API kieu OpenAI)."""
    if not LLM_KEY:
        return None
    prompt = ("Ban la ky su SRE. Duoi day la canh bao va du lieu quan sat tu cum Kubernetes chay "
              "ung dung microservices Online Boutique. Tra loi bang tieng Viet, toi da 150 tu, gom 3 muc: "
              "1) Nguyen nhan goc kha nang cao nhat (neu ro ten service), "
              "2) Bang chung (trich dan metric/span/log ben duoi), "
              "3) Hanh dong de xuat. Neu du lieu khong du de ket luan thi noi ro.\n\n" + ctx)
    r = await c.post(LLM_URL, timeout=60,
                     headers={"Authorization": f"Bearer {LLM_KEY}", "content-type": "application/json"},
                     json={"model": LLM_MODEL, "max_tokens": 1500, "temperature": 0.2, "reasoning_effort": "low",
                           "messages": [{"role": "user", "content": prompt}]})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def fallback(errs, spans, logs):
    lines = ["(Khong dung LLM) Tom tat tu dong:"]
    lines.append("- Loi nhieu nhat: " + (errs[0] if errs else "khong co"))
    lines.append("- Span loi: " + (spans[0] if spans else "khong co"))
    lines.append("- Log loi: " + (logs[0] if logs else "khong co"))
    return "\n".join(lines)


async def analyze(alert):
    labels = alert.get("labels", {})
    name = labels.get("alertname", "?")
    ns, svc = target(labels)
    end = time.time()
    start = min(to_ts(alert.get("startsAt", "")), end) - WINDOW * 60
    errs, spans, logs = [], [], []
    async with httpx.AsyncClient(timeout=20) as c:
        for fn, args, sink in ((prom_errors, (c, ns), errs),
                               (tempo_errors, (c, ns, start, end), spans),
                               (loki_logs, (c, ns, start, end), logs)):
            try:
                sink.extend(await fn(*args))
            except Exception as e:
                log.warning("%s loi: %s", fn.__name__, e)
        ctx = (f"Canh bao: {name} | namespace={ns} | service={svc or '?'}\n"
               f"Mo ta: {alert.get('annotations', {}).get('description', '')}\n\n"
               "== Prometheus: service | span | ti le loi ==\n" + "\n".join(errs or ["(khong co)"]) +
               "\n\n== Tempo: span loi ==\n" + "\n".join(spans or ["(khong co)"]) +
               "\n\n== Loki: log loi gan nhat ==\n" + "\n".join(logs or ["(khong co)"]))
        try:
            rca = await ask_llm(c, ctx) or fallback(errs, spans, logs)
        except Exception as e:
            log.warning("LLM loi: %s", e)
            rca = fallback(errs, spans, logs)
        msg = (f":rotating_light: *{name}* ({ns}{'/' + svc if svc else ''})\n{rca}\n"
               "_Rollback (ky su xac nhan): git revert commit gan nhat cua NT548-manifest qua PR; "
               "neu dang canary prod: kubectl argo rollouts abort frontend -n prod_")
        LAST.update(alert=name, namespace=ns, service=svc, context=ctx, rca=rca,
                    at=datetime.now(timezone.utc).isoformat())
        log.info("RCA %s (%s):\n%s", name, ns, rca)
        if SLACK:
            try:
                (await c.post(SLACK, json={"text": to_slack(msg)})).raise_for_status()
                log.info("Da gui Slack")
            except Exception as e:
                log.warning("Slack loi: %s (status=%s)", type(e).__name__, getattr(getattr(e, "response", None), "status_code", "-"))


@app.post("/webhook")
async def webhook(req: Request, bg: BackgroundTasks):
    body = await req.json()
    alerts = body.get("alerts", [])
    firing = [a for a in alerts if a.get("status") == "firing"]
    log.info("Nhan %d alert (%d firing)", len(alerts), len(firing))
    for a in firing[:3]:
        bg.add_task(analyze, a)
    return {"received": len(firing)}


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/last")
def last():
    return LAST
