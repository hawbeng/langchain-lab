"""Incident store against a real Postgres (CI service). Runs only when TEST_DATABASE_URL is set, in its own
schema - never point it at the pilot's database."""
import os
import uuid

import pytest

from app import store

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set (needs a throwaway Postgres)")


@pytest.fixture
def db(monkeypatch):
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    schema = f"t_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
    pool = ConnectionPool(URL, open=True, kwargs={"autocommit": True, "row_factory": dict_row,
                                                  "options": f"-c search_path={schema}"})
    monkeypatch.setattr(store, "_pool", None)
    store.configure(pool)
    yield store
    pool.close()
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute(f"DROP SCHEMA {schema} CASCADE")


def _finding(fp="workload_unhealthy:c-1:demo/Deployment/web"):
    return {"fingerprint": fp, "kind": "workload_unhealthy", "severity": "warning", "cluster": "harvester-01",
            "title": "Deployment/web in demo: CrashLoopBackOff", "evidence": {"restarts": 3}}


def test_flapping_finding_reopens_its_incident_instead_of_a_new_one(db):
    new, _ = db.reconcile([_finding()])
    iid = new[0]
    db.set_status(iid, "triaged", summary="ROOT CAUSE: x")
    _, resolved = db.reconcile([])
    assert [r["id"] for r in resolved] == [iid] and resolved[0]["resolution"] == "condition cleared"
    new, _ = db.reconcile([_finding()])  # back again: same incident, analysis kept, no new triage
    row = db.get(iid)
    assert new == [] and row["resolved_at"] is None and row["status"] == "triaged" and row["reopened"] == 1
    assert row["summary"] == "ROOT CAUSE: x"


def test_incident_without_analysis_reopens_as_open(db):
    iid = db.reconcile([_finding()])[0][0]
    db.reconcile([])
    assert db.reconcile([_finding()])[0] == [] and db.get(iid)["status"] == "open"


def test_old_or_remediated_incident_is_not_reopened(db, monkeypatch):
    iid = db.reconcile([_finding()])[0][0]
    db.set_status(iid, "verifying", summary="ROOT CAUSE: x")
    _, resolved = db.reconcile([])
    assert resolved[0]["resolution"] == "fixed after approved remediation"
    new, _ = db.reconcile([_finding()])  # the fix did not hold: a fresh incident and a fresh look
    assert new and new[0] != iid
    db.reconcile([])
    monkeypatch.setattr(store, "FLAP_HOURS", 0)  # damping off: always a new incident
    assert db.reconcile([_finding()])[0]


def test_recurrences_counts_earlier_incidents_of_the_same_problem(db, monkeypatch):
    monkeypatch.setattr(store, "FLAP_HOURS", 0)  # every return is a new incident
    ids = []
    for _ in range(3):
        ids.append(db.reconcile([_finding()])[0][0])
        db.reconcile([])
    assert db.recurrences(_finding()["fingerprint"], 7, exclude_id=ids[-1]) == 2
    assert db.recurrences("other", 7) == 0
