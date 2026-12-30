"""Two-process, PostgreSQL-restart regression for signed nonfinal outcomes."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest

import psycopg

import quota_v2_outcome_ledger as ledger

HERE = Path(__file__).resolve().parent
DSN = os.environ["QUOTA_TEST_DSN"]
if (not __debug__ or os.environ.get("XMESH_AUDIT_DISPOSABLE") != "1" or
        DSN != "postgresql://quota_test:quota_test_disposable@127.0.0.1:5432/quota_test"):
    raise SystemExit("requires disposable local PostgreSQL fixture")


def snapshot():
    with psycopg.connect(DSN) as db:
        return [db.execute("SELECT to_jsonb(t) FROM public." + table + " t").fetchall()
                for table in ("quota_v2_accounts", "quota_v2_reservations",
                              "quota_v2_revocation_requests", "quota_v2_terminal_settlements")]


def stored():
    with psycopg.connect(DSN) as db:
        return db.execute("""
            SELECT replay_sha256, recorded_at::text FROM public.quota_v2_outcome_anchors
        """).fetchall()


def started():
    with psycopg.connect(DSN) as db:
        return db.execute("SELECT pg_postmaster_start_time()::text").fetchone()[0]


def check(root, phase):
    test = unittest.TestCase()
    rust = os.environ.get("OUTCOME_FIRST_WRITER") == "rust"
    if phase == "prepare":
        spec = importlib.util.spec_from_file_location(
            "sql_fixture", HERE / "test-quota-v2-signed-nonfinal-sql-isolation.py")
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        seed = fixture.SignedStopIsNotSettlementTests()
        seed.setUp()
        try:
            f = seed.fixture
            (root / "public.pem").write_bytes(f.pub.read_bytes())
            (root / "observation").write_bytes(f.raw(f.observation))
            (root / "stop").write_bytes(f.raw(f.stop))
            (root / "scope").write_text(json.dumps([seed.scope, fixture.fixture_module.EXPECTED_INBOUND_ROSTER]))
            for i, count in enumerate((0, 3)):
                _, archive, binding = fixture.outcome.signed_outcomes(f, unclaimed=count)
                (root / f"archive{i}").write_bytes(archive)
                (root / f"binding{i}").write_bytes(binding)
            if rust:
                # A valid signature alone cannot rescue ambiguous or inconsistent evidence.
                doc = json.loads(archive)
                next(iter(doc["reads"].values()))["claimedBytes"] = 1000
                for index, raw in enumerate((b'{"version":1,' + archive[1:], f.raw(doc)), 2):
                    payload = json.loads(binding)["payload"]
                    payload["archiveSha256"] = hashlib.sha256(raw).hexdigest()
                    signed = f.sign(payload, fixture.outcome.audit.DOMAIN)
                    (root / f"archive{index}").write_bytes(raw)
                    (root / f"binding{index}").write_bytes(f.raw(signed))
        finally:
            seed.doCleanups()
        with psycopg.connect(DSN) as db:
            db.execute((HERE / "quota_v2_outcome_ledger.sql").read_text())
        (root / "before").write_text(json.dumps(snapshot()))
        (root / "started").write_text(started())
    else:
        test.assertNotEqual(started(), (root / "started").read_text())

    scope, roster = json.loads((root / "scope").read_text())
    args = ((root / "observation").read_bytes(), (root / "stop").read_bytes(),
            root / "public.pem", scope, tuple(roster))
    pairs = [((root / f"archive{i}").read_bytes(), (root / f"binding{i}").read_bytes())
             for i in range(2)]

    def deliver(i, retry):
        return ledger.record(DSN, *pairs[i], *args, replay_only=retry)

    if phase == "prepare":
        with test.assertRaisesRegex(ValueError, "missing outcome history"):
            deliver(0, True)
        with test.assertRaises(ValueError):
            ledger.record(DSN, pairs[0][0], pairs[1][1], *args, replay_only=False)
        with psycopg.connect(DSN) as db:
            db.execute("UPDATE quota_v2_revocation_requests SET applied_revision=applied_revision+1")
        with test.assertRaisesRegex(ValueError, "no matching applied revocation"):
            deliver(0, False)
        with psycopg.connect(DSN) as db:
            db.execute("UPDATE quota_v2_revocation_requests SET applied_revision=applied_revision-1")
        test.assertEqual(stored(), [])

        if rust:
            subprocess.run(["openssl", "pkey", "-pubin", "-in", root / "public.pem",
                            "-outform", "DER", "-out", root / "public.der"], check=True)
            result = subprocess.run([
                "cargo", "test", "--manifest-path", "backend/Cargo.toml", "--bin", "xmesh-api",
                "quota_wal_transport::outcome_replay::register::postgres_first_delivery",
                "--", "--ignored", "--exact",
            ], check=True, text=True, stdout=subprocess.PIPE, env=dict(os.environ, OUTCOME_FIXTURE=str(root)))
            print(result.stdout)
            test.assertIn("test result: ok. 1 passed", result.stdout)
            test.assertEqual(len(stored()), 1)

        barrier = threading.Barrier(6, timeout=15)

        def compete(i):
            barrier.wait()
            try:
                return i, deliver(i, False)
            except ValueError as exc:
                if str(exc) != "conflicting signed outcome replay":
                    raise
                return i, None

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(compete, [0, 1] * 3))
        winners = [i for i, result in results if result and result["firstRecorded"]]
        test.assertEqual(len(winners), 0 if rust else 1)
        accepted = {i for i, result in results if result}
        test.assertEqual(len(accepted), 1)
        winner = accepted.pop()
        if not rust:
            test.assertEqual(winners, [winner])
        for i, result in results:
            test.assertEqual(result is not None, i == winner)
        rows = stored()
        test.assertEqual(len(rows), 1)
        (root / "reference").write_text(json.dumps([winner, rows[0]]))
    winner, reference = json.loads((root / "reference").read_text())
    test.assertEqual(stored(), [tuple(reference)])
    for retry in (True, False):
        with test.assertRaisesRegex(ValueError, "conflicting signed outcome replay"):
            deliver(1-winner, retry)
        report = deliver(winner, retry)
        test.assertEqual(report["outcomeReplaySha256"], reference[0])
        for flag in ("firstRecorded", "settlementEligible", "finalMeterVerified"):
            test.assertIs(report[flag], False)
        test.assertEqual(report["refundableBytes"], 0)
    for statement in ("UPDATE quota_v2_outcome_anchors SET revision=revision+1",
                      "DELETE FROM quota_v2_outcome_anchors", "TRUNCATE quota_v2_outcome_anchors"):
        with test.assertRaises(psycopg.errors.InsufficientPrivilege):
            with psycopg.connect(DSN) as db:
                db.execute(statement)
    test.assertEqual(stored(), [tuple(reference)])
    test.assertEqual(json.dumps(snapshot(), sort_keys=True),
                     json.dumps(json.loads((root / "before").read_text()), sort_keys=True))
    print("PASS", phase, "one immutable signed outcome, unchanged quota, no refund")


if __name__ == "__main__":
    phase, directory = sys.argv[1:]
    if phase not in ("prepare", "recover"):
        raise SystemExit("unknown phase")
    check(Path(directory), phase)
