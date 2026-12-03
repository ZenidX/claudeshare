"""ClaudeShare — control del uso semanal de una suscripción de Claude compartida.

Cada Claude Code con el plugin `claude-share` envía, al acabar cada turno:
  - el coste acumulado (estimado, USD) de su sesión,
  - el % de la ventana semanal (seven_day) y de 5 h de la cuenta.

El servidor reparte cada subida del % semanal entre los dispositivos según el
coste que reportaron en ese intervalo. Lo que sube sin que ningún dispositivo con
plugin lo justifique va a «otros» (alguien usando la cuenta sin plugin).

Todo es estimación: el coste es el que calcula Claude Code en local, y el % de la
cuenta llega con un decimal como mucho.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import statistics
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

DB_PATH = Path(os.environ.get("CLAUDESHARE_DB", "/data/claudeshare.db"))
# Intervalos más largos que esto no sirven para calibrar % por dólar.
CALIB_MAX_GAP_S = 15 * 60
# Margen sobre lo esperado antes de mandar el exceso a «otros».
TOLERANCE = 1.3

app = FastAPI(title="ClaudeShare")


# ---------------------------------------------------------------- base de datos
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  token_hash TEXT UNIQUE NOT NULL,
  quota_pct REAL,               -- % máximo de la semana; NULL = sin límite
  active INTEGER NOT NULL DEFAULT 1,
  color TEXT NOT NULL,
  created_at REAL NOT NULL,
  last_seen REAL
);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY,
  device_id INTEGER NOT NULL REFERENCES devices(id),
  ts REAL NOT NULL,
  session_id TEXT NOT NULL,
  cost_usd REAL NOT NULL,       -- acumulado de la sesión
  cost_delta REAL NOT NULL,     -- lo gastado desde el reporte anterior de la sesión
  pct7 REAL,
  resets7 TEXT,
  pct5 REAL,
  resets5 TEXT
);
CREATE INDEX IF NOT EXISTS reports_window ON reports(resets7, ts);
CREATE INDEX IF NOT EXISTS reports_session ON reports(device_id, session_id, ts);
-- Cada turno (y cada subagente) con sus tokens por modelo, tal como lo da Claude Code.
CREATE TABLE IF NOT EXISTS turns (
  id INTEGER PRIMARY KEY,
  device_id INTEGER NOT NULL REFERENCES devices(id),
  received_at REAL NOT NULL,
  session_id TEXT NOT NULL,
  turn_id TEXT NOT NULL,
  agent_id TEXT,
  ended_at REAL,                -- ms epoch del cliente
  duration_ms REAL,
  reason TEXT,
  model TEXT,
  input_tokens INTEGER,
  output_tokens INTEGER,
  cache_read_input_tokens INTEGER,
  cache_creation_input_tokens INTEGER,
  ephemeral_5m_input_tokens INTEGER,
  ephemeral_1h_input_tokens INTEGER,
  UNIQUE(device_id, session_id, turn_id, agent_id)
);
CREATE INDEX IF NOT EXISTS turns_device_ts ON turns(device_id, received_at);
-- Copias del stats-cache.json de cada dispositivo (lo que enseña /stats).
CREATE TABLE IF NOT EXISTS stats_snapshots (
  id INTEGER PRIMARY KEY,
  device_id INTEGER NOT NULL REFERENCES devices(id),
  received_at REAL NOT NULL,
  last_computed_date TEXT,
  stats TEXT NOT NULL,
  UNIQUE(device_id, last_computed_date)
);
"""

# Columnas añadidas después de la primera versión.
MIGRATIONS = [
    "ALTER TABLE reports ADD COLUMN raw TEXT",
    "ALTER TABLE reports ADD COLUMN client_version TEXT",
]

PALETTE = ["#4e79a7", "#f28e2b", "#59a14f", "#b07aa1", "#edc948",
           "#76b7b2", "#ff9da7", "#9c755f", "#e15759", "#bab0ac"]
OTHERS_COLOR = "#e15759"


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


with db() as _c:
    _c.executescript(SCHEMA)
    for _m in MIGRATIONS:
        try:
            _c.execute(_m)
        except sqlite3.OperationalError:
            pass  # ya aplicada


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------- autenticación
def device_from_token(authorization: str = Header(default="")) -> sqlite3.Row:
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "falta el token del dispositivo")
    with db() as con:
        row = con.execute("SELECT * FROM devices WHERE token_hash=?",
                          (hash_token(token),)).fetchone()
    if row is None:
        raise HTTPException(401, "token desconocido")
    return row


def admin(remote_user: str = Header(default="")) -> None:
    """El panel va detrás de tinyauth (Traefik). tinyauth pone Remote-User tras el
    login; Traefik solo enruta las rutas de admin por ese router, así que sin la
    cabecera es que alguien ha llegado por otro camino."""
    if not remote_user:
        raise HTTPException(401, "sin sesión de tinyauth")


# ---------------------------------------------------------------- reparto
def current_window(con) -> str | None:
    row = con.execute("SELECT resets7 FROM reports WHERE resets7 IS NOT NULL "
                      "ORDER BY ts DESC LIMIT 1").fetchone()
    return row["resets7"] if row else None


def window_key(resets: str | None) -> str | None:
    """El instante de reset puede variar unos segundos entre lecturas: agrupa por hora."""
    if not resets:
        return None
    try:
        dt = datetime.fromisoformat(resets.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
    except ValueError:
        return resets[:13]


def summarize(con) -> dict:
    devices = {r["id"]: dict(r) for r in con.execute("SELECT * FROM devices ORDER BY id")}
    latest = con.execute("SELECT * FROM reports WHERE pct7 IS NOT NULL "
                         "ORDER BY ts DESC LIMIT 1").fetchone()
    result = {
        "window_resets_at": None, "account_pct": None, "five_hour_pct": None,
        "five_hour_resets_at": None, "pct_per_usd": None, "updated_at": None,
        "devices": [], "others_pct": 0.0,
    }
    used = {d: 0.0 for d in devices}
    cost = {d: 0.0 for d in devices}
    if latest is not None:
        key = window_key(latest["resets7"])
        rows = [r for r in con.execute("SELECT * FROM reports ORDER BY ts")
                if window_key(r["resets7"]) == key]
        result.update(window_resets_at=latest["resets7"], account_pct=latest["pct7"],
                      five_hour_pct=latest["pct5"], five_hour_resets_at=latest["resets5"],
                      updated_at=latest["ts"])
        others, k = attribute(rows, used, cost)
        result["others_pct"] = round(others, 1)
        result["pct_per_usd"] = k
    for d_id, d in devices.items():
        quota = d["quota_pct"]
        blocked_reason = None
        if not d["active"]:
            blocked_reason = "dado de baja"
        elif quota is not None and used[d_id] >= quota:
            blocked_reason = f"cuota semanal agotada ({used[d_id]:.1f}% de {quota:g}%)"
        result["devices"].append({
            "id": d_id, "name": d["name"], "color": d["color"],
            "used_pct": round(used[d_id], 1), "cost_usd": round(cost[d_id], 2),
            "quota_pct": quota, "active": bool(d["active"]),
            "last_seen": d["last_seen"], "blocked_reason": blocked_reason,
        })
    return result


def attribute(rows: list[sqlite3.Row], used: dict, cost: dict) -> tuple[float, float | None]:
    """Reparte el % semanal entre dispositivos; devuelve (% otros, % por USD)."""
    readings = [r for r in rows if r["pct7"] is not None]
    if not readings:
        return 0.0, None

    # Intervalos entre lecturas consecutivas de la cuenta (vengan de quien vengan).
    intervals = []  # (dpct, {device: cost}, gap_s)
    prev_pct, prev_ts = 0.0, None
    pending: dict[int, float] = {}
    for r in rows:
        if r["cost_delta"] > 0:
            pending[r["device_id"]] = pending.get(r["device_id"], 0.0) + r["cost_delta"]
            cost[r["device_id"]] = cost.get(r["device_id"], 0.0) + r["cost_delta"]
        if r["pct7"] is None:
            continue
        dpct = max(0.0, r["pct7"] - prev_pct)
        gap = None if prev_ts is None else r["ts"] - prev_ts
        intervals.append((dpct, pending, gap))
        pending = {}
        prev_pct, prev_ts = max(prev_pct, r["pct7"]), r["ts"]

    # Calibración: % por USD en intervalos cortos con un solo dispositivo gastando.
    ratios = [dpct / sum(c.values()) for dpct, c, gap in intervals
              if gap is not None and gap <= CALIB_MAX_GAP_S and len(c) == 1
              and sum(c.values()) >= 0.05]
    k = statistics.median(ratios) if len(ratios) >= 3 else None

    others = 0.0
    for i, (dpct, c, _gap) in enumerate(intervals):
        spent = sum(c.values())
        if dpct <= 0:
            continue
        if i == 0:
            # La primera lectura de la semana trae todo lo gastado antes de que
            # nadie con plugin reportara: no se puede saber de quién es.
            others += dpct
            continue
        if spent <= 0:
            others += dpct
            continue
        explained = dpct if k is None else min(dpct, k * spent * TOLERANCE)
        others += dpct - explained
        for d_id, v in c.items():
            used[d_id] = used.get(d_id, 0.0) + explained * v / spent
    return others, (round(k, 3) if k is not None else None)


# ---------------------------------------------------------------- API dispositivos
class RateLimit(BaseModel):
    kind: str
    percentUsed: float
    resetsAt: str | None = None


class Turn(BaseModel):
    turn_id: str = Field(max_length=128)
    agent_id: str | None = Field(default=None, max_length=128)
    ended_at: float | None = None
    duration_ms: float | None = None
    reason: str | None = Field(default=None, max_length=32)
    model: str | None = Field(default=None, max_length=128)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    ephemeral_5m_input_tokens: int | None = None
    ephemeral_1h_input_tokens: int | None = None


class Report(BaseModel):
    session_id: str = Field(max_length=128)
    cost_usd: float = Field(ge=0)
    rate_limits: list[RateLimit] = []
    turns: list[Turn] = Field(default=[], max_length=1000)
    client_version: str | None = Field(default=None, max_length=64)


@app.post("/api/report")
def report(body: Report, device=Depends(device_from_token)):
    now = time.time()
    lim = {r.kind: r for r in body.rate_limits}
    s7, s5 = lim.get("seven_day"), lim.get("five_hour")
    raw = json.dumps([r.model_dump() for r in body.rate_limits])
    with db() as con:
        prev = con.execute("SELECT cost_usd FROM reports WHERE device_id=? AND session_id=? "
                           "ORDER BY ts DESC LIMIT 1", (device["id"], body.session_id)).fetchone()
        delta = body.cost_usd - prev["cost_usd"] if prev else body.cost_usd
        if delta < 0:  # /clear u otra sesión con el mismo id: empieza de nuevo
            delta = body.cost_usd
        con.execute("INSERT INTO reports(device_id, ts, session_id, cost_usd, cost_delta, "
                    "pct7, resets7, pct5, resets5, raw, client_version) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (device["id"], now, body.session_id, body.cost_usd, delta,
                     s7.percentUsed if s7 else None, s7.resetsAt if s7 else None,
                     s5.percentUsed if s5 else None, s5.resetsAt if s5 else None,
                     raw, body.client_version))
        con.executemany(
            "INSERT OR IGNORE INTO turns(device_id, received_at, session_id, turn_id, agent_id, "
            "ended_at, duration_ms, reason, model, input_tokens, output_tokens, "
            "cache_read_input_tokens, cache_creation_input_tokens, ephemeral_5m_input_tokens, "
            "ephemeral_1h_input_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(device["id"], now, body.session_id, t.turn_id, t.agent_id or "", t.ended_at,
              t.duration_ms, t.reason, t.model, t.input_tokens, t.output_tokens,
              t.cache_read_input_tokens, t.cache_creation_input_tokens,
              t.ephemeral_5m_input_tokens, t.ephemeral_1h_input_tokens) for t in body.turns])
        con.execute("UPDATE devices SET last_seen=? WHERE id=?", (now, device["id"]))
        return public_status(con, device["id"])


class StatsIn(BaseModel):
    stats: dict


@app.post("/api/stats")
def stats_upload(body: StatsIn, device=Depends(device_from_token)):
    raw = json.dumps(body.stats)
    if len(raw) > 2_000_000:
        raise HTTPException(413, "stats demasiado grandes")
    with db() as con:
        con.execute("INSERT INTO stats_snapshots(device_id, received_at, last_computed_date, stats) "
                    "VALUES (?,?,?,?) ON CONFLICT(device_id, last_computed_date) DO UPDATE SET "
                    "received_at=excluded.received_at, stats=excluded.stats",
                    (device["id"], time.time(), str(body.stats.get("lastComputedDate")), raw))
    return {"ok": True}


@app.get("/api/status")
def status(device=Depends(device_from_token)):
    with db() as con:
        con.execute("UPDATE devices SET last_seen=? WHERE id=?", (time.time(), device["id"]))
        return public_status(con, device["id"])


def public_status(con, device_id: int) -> dict:
    s = summarize(con)
    me = next(d for d in s["devices"] if d["id"] == device_id)
    return {
        "account_pct": s["account_pct"], "window_resets_at": s["window_resets_at"],
        "others_pct": s["others_pct"],
        "devices": [{"name": d["name"], "color": d["color"], "used_pct": d["used_pct"]}
                    for d in s["devices"] if d["used_pct"] > 0 or d["id"] == device_id],
        "me": {"name": me["name"], "used_pct": me["used_pct"], "quota_pct": me["quota_pct"],
               "blocked_reason": me["blocked_reason"]},
    }


# ---------------------------------------------------------------- API admin
class DeviceIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    quota_pct: float | None = Field(default=None, ge=0, le=100)


class DevicePatch(BaseModel):
    quota_pct: float | None = Field(default=None, ge=0, le=100)
    clear_quota: bool = False
    active: bool | None = None


@app.get("/api/admin/summary", dependencies=[Depends(admin)])
def admin_summary():
    with db() as con:
        return summarize(con)


@app.post("/api/admin/devices", dependencies=[Depends(admin)])
def create_device(body: DeviceIn):
    token = secrets.token_urlsafe(24)
    with db() as con:
        n = con.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        try:
            con.execute("INSERT INTO devices(name, token_hash, quota_pct, color, created_at) "
                        "VALUES (?,?,?,?,?)", (body.name, hash_token(token), body.quota_pct,
                                               PALETTE[n % len(PALETTE)], time.time()))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "ya existe un dispositivo con ese nombre")
    # El token solo se enseña una vez.
    return {"name": body.name, "token": token}


@app.patch("/api/admin/devices/{device_id}", dependencies=[Depends(admin)])
def patch_device(device_id: int, body: DevicePatch):
    with db() as con:
        if body.clear_quota:
            con.execute("UPDATE devices SET quota_pct=NULL WHERE id=?", (device_id,))
        elif body.quota_pct is not None:
            con.execute("UPDATE devices SET quota_pct=? WHERE id=?", (body.quota_pct, device_id))
        if body.active is not None:
            con.execute("UPDATE devices SET active=? WHERE id=?", (int(body.active), device_id))
    return {"ok": True}


@app.post("/api/admin/devices/{device_id}/token", dependencies=[Depends(admin)])
def rotate_token(device_id: int):
    token = secrets.token_urlsafe(24)
    with db() as con:
        con.execute("UPDATE devices SET token_hash=? WHERE id=?", (hash_token(token), device_id))
    return {"token": token}


@app.get("/api/admin/tokens", dependencies=[Depends(admin)])
def admin_tokens(days: int = 7):
    """Tokens medidos por dispositivo y modelo (turnos) y el /stats diario de cada uno."""
    since = time.time() - days * 86400
    with db() as con:
        names = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM devices")}
        turns = [dict(r, device=names.get(r["device_id"])) for r in con.execute(
            "SELECT device_id, model, COUNT(*) AS turns, SUM(agent_id != '') AS subagent_turns, "
            "SUM(input_tokens) AS input, SUM(output_tokens) AS output, "
            "SUM(cache_read_input_tokens) AS cache_read, "
            "SUM(cache_creation_input_tokens) AS cache_write "
            "FROM turns WHERE received_at >= ? GROUP BY device_id, model "
            "ORDER BY device_id, output DESC", (since,))]
        daily = []
        for r in con.execute(
                "SELECT s.device_id, s.stats, s.received_at FROM stats_snapshots s JOIN ("
                "SELECT device_id, MAX(received_at) m FROM stats_snapshots GROUP BY device_id) x "
                "ON s.device_id = x.device_id AND s.received_at = x.m"):
            st = json.loads(r["stats"])
            rows = {d["date"]: {"tokens_by_model": d.get("tokensByModel", {})}
                    for d in st.get("dailyModelTokens", [])[-days - 1:]}
            for d in st.get("dailyActivity", [])[-days - 1:]:
                rows.setdefault(d["date"], {}).update(messages=d.get("messageCount"),
                                                       tool_calls=d.get("toolCallCount"))
            daily.append({"device": names.get(r["device_id"]), "received_at": r["received_at"],
                          "last_computed_date": st.get("lastComputedDate"),
                          "days": [{"date": k, **v} for k, v in sorted(rows.items())]})
    return {"turns": turns, "stats_daily": daily}


@app.get("/api/admin/export", dependencies=[Depends(admin)])
def admin_export():
    """Todo lo guardado, sin los hashes de los tokens."""
    with db() as con:
        out = {}
        for table in ("devices", "reports", "turns", "stats_snapshots"):
            rows = [dict(r) for r in con.execute(f"SELECT * FROM {table}")]
            for row in rows:
                row.pop("token_hash", None)
                if table == "stats_snapshots":
                    row["stats"] = json.loads(row["stats"])
            out[table] = rows
    return out


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(admin)])
def panel():
    return (Path(__file__).parent / "panel.html").read_text(encoding="utf-8")


@app.get("/health")
def health():
    return {"ok": True}
