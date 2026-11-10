"""Postgres-backed incident store and audit log for the AI-ops pilot.

Lives in the same database as the LangGraph checkpointer. One active incident per
fingerprint (partial unique index); a finding that disappears resolves its incident, and
one that comes back opens a new incident - unless it is flapping: a finding that returns within
AIOPS_FLAP_HOURS of clearing on its own reopens that incident (its analysis kept, counted in `reopened`)
instead of opening a new one, so a flapping workload costs one LLM triage, not one per flap.

Incident status lifecycle:
  open -> triaging -> triaged                       (root cause written, no action proposed)
                   -> awaiting_approval -> executing -> verifying -> resolved (fixed) | escalated (still failing)
                   -> auto_pending (LOW risk, veto window) -> executing -> verifying -> ...
                      awaiting_approval / auto_pending --reject/veto--> triaged
  any active status -> resolved                     (condition cleared on its own)
"""
import json
import os

SCHEMA = """
CREATE TABLE IF NOT EXISTS aiops_incidents (
  id              BIGSERIAL PRIMARY KEY,
  fingerprint     TEXT NOT NULL,
  kind            TEXT NOT NULL,
  severity        TEXT NOT NULL,
  cluster         TEXT,
  title           TEXT NOT NULL,
  evidence        JSONB NOT NULL DEFAULT '{}',
  status          TEXT NOT NULL DEFAULT 'open',
  first_seen      TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_seen       TIMESTAMPTZ NOT NULL DEFAULT now(),
  resolved_at     TIMESTAMPTZ,
  resolution      TEXT,
  thread_id       TEXT,
  summary         TEXT,
  proposed_action JSONB,
  action_at       TIMESTAMPTZ,
  verify_sweeps   INT NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS aiops_incidents_active_fp
  ON aiops_incidents (fingerprint) WHERE resolved_at IS NULL;
ALTER TABLE aiops_incidents ADD COLUMN IF NOT EXISTS risk TEXT;
ALTER TABLE aiops_incidents ADD COLUMN IF NOT EXISTS auto_execute_at TIMESTAMPTZ;
ALTER TABLE aiops_incidents ADD COLUMN IF NOT EXISTS auto_executed BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE aiops_incidents ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ;
ALTER TABLE aiops_incidents ADD COLUMN IF NOT EXISTS reopened INT NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS aiops_actions (
  id          BIGSERIAL PRIMARY KEY,
  at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  incident_id BIGINT,
  thread_id   TEXT,
  tool        TEXT NOT NULL,
  args        JSONB NOT NULL,
  decision    TEXT NOT NULL,          -- approved | rejected | blocked
  decided_by  TEXT,
  result      TEXT
);
CREATE TABLE IF NOT EXISTS aiops_sweeps (
  id          BIGSERIAL PRIMARY KEY,
  started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at TIMESTAMPTZ,
  findings    INT, opened INT, resolved INT, triaged INT,
  error       TEXT
);
"""
ACTIVE = "resolved_at IS NULL"
FLAP_HOURS = float(os.environ.get("AIOPS_FLAP_HOURS", "6"))
_pool = None


def configure(pool):
    global _pool
    _pool = pool
    with _pool.connection() as c:
        for stmt in filter(str.strip, SCHEMA.split(";")):  # psycopg3 extended protocol: one statement per call
            c.execute(stmt, prepare=False)


def enabled():
    return _pool is not None


def _q(sql, params=(), one=False):
    # prepare=False: no server-side prepared plans for these low-volume queries, so a schema change made by a
    # newer replica (ALTER TABLE during a rolling update) cannot break this one with "cached plan must not
    # change result type".
    with _pool.connection() as c:
        cur = c.execute(sql, params, prepare=False)
        if cur.description is None:
            return None
        return cur.fetchone() if one else cur.fetchall()


# ---------------------------------------------------------------- incidents
def reconcile(findings):
    """Upsert this sweep's findings; resolve active incidents whose finding is gone.
    Returns (new_incident_ids, resolved_incident_rows)."""
    new_ids = []
    seen = set()
    for f in findings:
        seen.add(f["fingerprint"])
        row = _q(f"SELECT id FROM aiops_incidents WHERE fingerprint=%s AND {ACTIVE}", (f["fingerprint"],), one=True)
        if row:
            _q("UPDATE aiops_incidents SET last_seen=now(), title=%s, evidence=%s, severity=%s WHERE id=%s",
               (f["title"], json.dumps(f["evidence"], default=str), f["severity"], row["id"]))
        elif not _reopen_flapping(f):
            row = _q("""INSERT INTO aiops_incidents (fingerprint, kind, severity, cluster, title, evidence)
                        VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                     (f["fingerprint"], f["kind"], f["severity"], f.get("cluster"), f["title"],
                      json.dumps(f["evidence"], default=str)), one=True)
            new_ids.append(row["id"])
    resolved = []
    for inc in _q(f"SELECT id, fingerprint, status, auto_executed FROM aiops_incidents WHERE {ACTIVE}"):
        if inc["fingerprint"] not in seen:
            if inc["status"] == "executing":
                continue  # an action is running right now; let it finish and record its outcome
            why = ("condition cleared" if inc["status"] != "verifying" else
                   "fixed by automatic remediation" if inc["auto_executed"] else "fixed after approved remediation")
            resolved.append(_q("""UPDATE aiops_incidents SET resolved_at=now(), status='resolved', resolution=%s
                                  WHERE id=%s RETURNING *""", (why, inc["id"]), one=True))
    return new_ids, resolved


def _reopen_flapping(f):
    """Reopen the incident this finding last had if it cleared ON ITS OWN within FLAP_HOURS. Its analysis is
    kept (no new triage, no new notification); any old proposal is dropped, never re-run. Returns the id or None.
    Incidents closed by a remediation are not reopened: a fix that did not hold deserves a fresh look."""
    if FLAP_HOURS <= 0:
        return None
    row = _q("""UPDATE aiops_incidents SET resolved_at=NULL, resolution=NULL, last_seen=now(), updated_at=now(),
                  title=%s, evidence=%s, severity=%s, reopened=reopened+1,
                  status=CASE WHEN summary IS NULL OR summary LIKE 'triage failed%%' THEN 'open' ELSE 'triaged' END,
                  proposed_action=NULL, risk=NULL, auto_execute_at=NULL, verify_sweeps=0
                WHERE id = (SELECT id FROM aiops_incidents WHERE fingerprint=%s AND resolved_at IS NOT NULL
                            ORDER BY resolved_at DESC LIMIT 1)
                  AND resolution='condition cleared' AND resolved_at > now() - make_interval(secs => %s)
                RETURNING id""",
             (f["title"], json.dumps(f["evidence"], default=str), f["severity"], f["fingerprint"],
              FLAP_HOURS * 3600), one=True)
    return row and row["id"]


def recurrences(fingerprint, days=7, exclude_id=None):
    """Earlier incidents with the same fingerprint opened in the last `days` days."""
    return _q("""SELECT count(*) AS n FROM aiops_incidents WHERE fingerprint=%s AND id <> %s
                 AND first_seen > now() - make_interval(days => %s)""",
              (fingerprint, exclude_id or 0, days), one=True)["n"]


def claim(incident_id, from_statuses):
    """Atomically move an incident to 'executing' if it is still in one of from_statuses (human approve vs.
    veto-timer races, several replicas). Returns the row, or None if someone else got there first."""
    return _q(f"""UPDATE aiops_incidents SET status='executing', updated_at=now() WHERE id=%s AND status = ANY(%s)
                  AND {ACTIVE} RETURNING *""", (incident_id, list(from_statuses)), one=True)


def claim_due_auto():
    """Claim every auto_pending incident whose veto window has expired."""
    return _q(f"""UPDATE aiops_incidents SET status='executing', updated_at=now() WHERE id IN (
                    SELECT id FROM aiops_incidents WHERE status='auto_pending' AND auto_execute_at <= now() AND {ACTIVE}
                    FOR UPDATE SKIP LOCKED) RETURNING *""")


def recover_interrupted(triage_minutes=10, execute_minutes=15):
    """Work cut off by a pod restart. Call while holding the sweep lock (triage only runs under it).
    Stuck triage -> 'open' (re-triaged); stuck execution -> 'escalated' (never silently retried)."""
    retriage = _q(f"""UPDATE aiops_incidents SET status='open', summary=NULL, updated_at=now()
                      WHERE status='triaging' AND {ACTIVE}
                      AND coalesce(updated_at, first_seen) < now() - make_interval(mins => %s) RETURNING id""",
                  (triage_minutes,))
    escalated = _q(f"""UPDATE aiops_incidents SET status='escalated', updated_at=now(),
                       resolution='execution was interrupted (pod restart?) - check the target, then re-triage'
                       WHERE status='executing' AND {ACTIVE}
                       AND coalesce(updated_at, first_seen) < now() - make_interval(mins => %s) RETURNING *""",
                   (execute_minutes,))
    return [r["id"] for r in retriage], escalated


def tick_verifying(max_sweeps):
    """Incidents still failing after an approved fix: escalate after max_sweeps checks."""
    _q(f"UPDATE aiops_incidents SET verify_sweeps = verify_sweeps + 1 WHERE status='verifying' AND {ACTIVE}")
    return _q(f"""UPDATE aiops_incidents SET status='escalated',
                  resolution='remediation did not clear the condition - needs a human'
                  WHERE status='verifying' AND verify_sweeps >= %s AND {ACTIVE} RETURNING *""", (max_sweeps,))


def set_status(incident_id, status, **fields):
    cols = ["status=%s", "updated_at=now()"] + [f"{k}=%s" for k in fields]
    vals = [status] + [json.dumps(v, default=str) if k in ("proposed_action", "evidence") else v
                       for k, v in fields.items()]
    _q(f"UPDATE aiops_incidents SET {', '.join(cols)} WHERE id=%s", (*vals, incident_id))


def get(incident_id):
    return _q("SELECT * FROM aiops_incidents WHERE id=%s", (incident_id,), one=True)


def get_by_thread(thread_id):
    return _q(f"SELECT * FROM aiops_incidents WHERE thread_id=%s AND {ACTIVE}", (thread_id,), one=True)


def list_incidents(include_resolved_hours=24):
    return _q("""SELECT * FROM aiops_incidents
                 WHERE resolved_at IS NULL OR resolved_at > now() - make_interval(hours => %s)
                 ORDER BY (resolved_at IS NULL) DESC,
                          CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, first_seen DESC""",
              (include_resolved_hours,))


# ---------------------------------------------------------------- audit + policy queries
def record_action(tool, args, decision, decided_by=None, result=None, incident_id=None, thread_id=None):
    _q("""INSERT INTO aiops_actions (incident_id, thread_id, tool, args, decision, decided_by, result)
          VALUES (%s,%s,%s,%s,%s,%s,%s)""",
       (incident_id, thread_id, tool, json.dumps(args, sort_keys=True), decision, decided_by, (result or "")[:2000]))


def list_actions(limit=50):
    return _q("SELECT * FROM aiops_actions ORDER BY at DESC LIMIT %s", (limit,))


def approved_count(minutes):
    return _q("SELECT count(*) AS n FROM aiops_actions WHERE decision='approved' AND at > now() - make_interval(mins => %s)",
              (minutes,), one=True)["n"]


def recently_approved(tool, args, minutes):
    return _q("""SELECT 1 FROM aiops_actions WHERE decision='approved' AND tool=%s AND args=%s
                 AND at > now() - make_interval(mins => %s) LIMIT 1""",
              (tool, json.dumps(args, sort_keys=True), minutes), one=True) is not None


# ---------------------------------------------------------------- sweeps
def sweep_started():
    return _q("INSERT INTO aiops_sweeps DEFAULT VALUES RETURNING id", one=True)["id"]


def sweep_finished(sweep_id, findings=0, opened=0, resolved=0, triaged=0, error=None):
    _q("""UPDATE aiops_sweeps SET finished_at=now(), findings=%s, opened=%s, resolved=%s, triaged=%s, error=%s
          WHERE id=%s""", (findings, opened, resolved, triaged, error, sweep_id))


def last_sweep():
    return _q("SELECT * FROM aiops_sweeps ORDER BY id DESC LIMIT 1", one=True)


def try_lock(conn, key=4242_0001):
    """Session advisory lock so only one replica sweeps at a time."""
    return conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (key,), prepare=False).fetchone()["ok"]


def unlock(conn, key=4242_0001):
    conn.execute("SELECT pg_advisory_unlock(%s)", (key,), prepare=False)
