"""Independent Nexus verification of the pinned Node outcome signer."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

import quota_v2_outcome_audit as audit

spec = importlib.util.spec_from_file_location(
    "stop_fixture", Path(__file__).with_name("test-quota-v2-stop-chain-audit.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
sys.path.insert(0, str(fixture.NODE / "tests"))
import journal_integrity as producer
import quota_v2_meter_wal_fixture as wal_fixture

# Keep the new Node signer separate from the older pinned stop-chain fixture.
ISSUE = """
import sys
from pathlib import Path
sys.path[:0] = ["tests", "experiments/xray-dataplane-fence"]
from quota_v2_outcome_binding import bind
a, o, pub, key = map(Path, sys.argv[1:])
sys.stdout.buffer.write(bind(a.read_bytes(), o.read_bytes(), 27, pub, key))
"""


def signed_outcomes(f, *, unclaimed=3, uncertain=4):
    obs = f.raw(f.observation)
    cp = f.observation["payload"]["checkpoint"]
    doc = {"version": 1, "settlementEligible": False, "checkpoint": cp,
           "reads": {}, "writes": {}}
    for row in cp["inboundMeters"]:
        prefix = "user>>>" + row["email"] + ">>>traffic>>>"
        doc["reads"][prefix + "uplink"] = {
            "chargedBytes": row["uplinkBytes"], "claimedBytes": row["uplinkBytes"] - unclaimed, "invalid": False}
        doc["writes"][prefix + "downlink"] = {
            "returnedBytes": row["downlinkBytes"] - uncertain, "uncertainBytes": uncertain, "invalid": False}
    archive = f.raw(doc).replace(b">", b"\\u003e")
    a, o = f.root / "archive", f.root / "obs"
    a.write_bytes(archive)
    o.write_bytes(obs)
    binding = subprocess.check_output(
        [sys.executable, "-I", "-c", ISSUE, a, o, f.pub, f.key],
        cwd=fixture.ROOT / ".ci-outcome-node", timeout=15)
    return doc, archive, binding


class OutcomeAuditTests(unittest.TestCase):
    def setUp(self):
        f = fixture.IndependentStopAuditTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.obs, self.stop = f.raw(f.observation), f.raw(f.stop)
        self.doc, self.archive, self.binding = signed_outcomes(f)

    def verify(self, **changes):
        args = dict(raw_archive=self.archive, raw_binding=self.binding, raw_observation=self.obs,
                    raw_stop=self.stop, public_key=self.f.pub, scope=fixture.SCOPE,
                    roster=fixture.EXPECTED_INBOUND_ROSTER)
        return audit.verify(**dict(args, **changes))

    def journal(self):
        # Only the test producer imports Node. Ask its real mount verifier for
        # the reference digest, including an unrelated user's stream.
        cp = self.doc["checkpoint"]
        folder = self.f.root / "journal"
        folder.mkdir(mode=0o700)
        wal_fixture.write_test_meter_intents(cp, folder)
        other = dict(cp, inboundMeters=[dict(email="xmesh-u102--vless-main",
                                            uplinkBytes=9, downlinkBytes=0)])
        wal_fixture.write_test_meter_intents(other, folder)
        stem = hashlib.sha256(b"xmesh-u101").hexdigest()
        fence = dict({k: cp[k] for k in producer.FIELDS}, schemaVersion=1)
        observed = {k: cp[k] for k in producer.CHECKPOINT}
        for kind, body in (("fence", fence), ("observed", observed)):
            path = folder / f"{kind}-{stem}.json"
            path.write_bytes(producer._canonical_go(body))
            path.chmod(0o600)
        docker = {"Mounts": [dict(Type="bind", Source=str(folder),
                                  Destination=producer.JOURNAL_DEST, RW=True)]}
        digest = producer.verify_poststop_journal(cp, folder, docker)
        payload = dict(self.f.stop["payload"], xrayJournalSha256=digest)
        stop = self.f.raw(self.f.sign(payload, fixture.node_stop.DOMAIN))
        inventory = (folder / "xmesh-meter-inventory-v1.jsonl").read_bytes()
        return dict(raw_archive=self.archive, raw_binding=self.binding, raw_observation=self.obs,
                    raw_stop=stop, public_key=self.f.pub, scope=fixture.SCOPE,
                    roster=fixture.EXPECTED_INBOUND_ROSTER, trusted_runtime="d"*64,
                    trusted_inventory_sha256=hashlib.sha256(inventory).hexdigest(),
                    inventory=inventory, streams={p.name: p.read_bytes() for p in folder.glob("meter-*.jsonl")})

    def test_signed_stop_matches_independent_wal_copy(self):
        args = self.journal()
        result = audit.verify_with_journal(**args)
        self.assertTrue(result["committedWalMatchesSignedStop"])
        self.assertEqual(result["reconstructedXrayJournalSha256"], result["nodeAttestedXrayJournalSha256"])
        self.assertEqual(result["uncertainWriteBytesForAudit"], 8)
        for key in ("xrayJournalIndependentlyVerified", "finalMeterVerified",
                    "settlementEligible", "applicationDeliveryVerified"):
            self.assertIs(result[key], False)
        self.assertEqual(result["refundableBytes"], 0)

        # The original synthetic stop also has a good signature but binds a different journal.
        with self.assertRaisesRegex(ValueError, "reconstructed journal"):
            audit.verify_with_journal(**dict(args, raw_stop=self.stop))
        for change in (dict(trusted_runtime="e"*64), dict(trusted_inventory_sha256="0"*64),
                       dict(inventory=args["inventory"] + b"\n")):
            with self.assertRaisesRegex(ValueError, "untrusted runtime"):
                audit.verify_with_journal(**dict(args, **change))
        for name in args["streams"]:
            reduced = args["streams"].copy()
            del reduced[name]
            with self.assertRaisesRegex(ValueError, "missing meter"):
                audit.verify_with_journal(**dict(args, streams=reduced))

    def test_well_formed_wal_with_different_counter_is_refused(self):
        args = self.journal()
        birth = json.loads(args["inventory"].splitlines()[0])
        name = birth["filename"]
        step = json.loads(args["streams"][name])
        extra = dict(step, sequence=2, previousBytes=step["nextBytes"],
                     nextBytes=step["nextBytes"] + 1, previousDigest=step["digest"], digest="")
        extra["digest"] = hashlib.sha256(producer._canonical_go(extra)).hexdigest()
        args["streams"][name] += producer._canonical_go(extra)
        with self.assertRaisesRegex(ValueError, "signed inbound meters"):
            audit.verify_with_journal(**args)

    def test_detached_binding_and_exact_replay(self):
        result = self.verify()
        self.assertEqual(self.verify(), result)
        self.assertEqual(result["unclaimedReadBytesForAudit"], 6)
        self.assertEqual(result["uncertainWriteBytesForAudit"], 8)
        self.assertEqual(result["observedRawBytesForAudit"], 140)
        for key in ("finalMeterVerified", "settlementEligible", "applicationDeliveryVerified"):
            self.assertIs(result[key], False)
        self.assertEqual(result["refundableBytes"], 0)

    def test_valid_but_different_diagnostics_are_not_a_replay(self):
        first = self.verify()
        anchor = first["outcomeReplaySha256"]
        args = (self.obs, self.stop, self.f.pub, fixture.SCOPE, fixture.EXPECTED_INBOUND_ROSTER)
        self.assertEqual(audit.verify_replay(anchor, self.archive, self.binding, *args), first)
        for missing in (None, "", True, "f"*63):
            with self.assertRaises(ValueError):
                audit.verify_replay(missing, self.archive, self.binding, *args)
        for unclaimed, uncertain in ((0, 0), (3, 5), (4, 4)):
            with self.subTest(unclaimed=unclaimed, uncertain=uncertain):
                _, raw, binding = signed_outcomes(self.f, unclaimed=unclaimed, uncertain=uncertain)
                second = audit.verify(raw, binding, *args)
                self.assertEqual(second["observedRawBytesForAudit"], first["observedRawBytesForAudit"])
                self.assertEqual(second["unclaimedReadBytesForAudit"], unclaimed * 2)
                self.assertEqual(second["uncertainWriteBytesForAudit"], uncertain * 2)
                self.assertFalse(second["settlementEligible"])
                with self.assertRaisesRegex(ValueError, "conflicting signed outcome"):
                    audit.verify_replay(anchor, raw, binding, *args)
        self.assertEqual(audit.verify_replay(anchor, self.archive, self.binding, *args), first)

    def test_wrong_bytes_signature_scope_or_roster(self):
        env = json.loads(self.binding)
        env["signature"] = "0"*128
        for changes in (dict(raw_archive=self.f.raw(self.doc)), dict(raw_binding=self.f.raw(env)),
                        dict(scope=dict(fixture.SCOPE, nodeId=28)),
                        dict(roster=fixture.EXPECTED_INBOUND_ROSTER[:1])):
            with self.assertRaises(ValueError):
                self.verify(**changes)

    def test_even_correctly_signed_inconsistent_archive_is_refused(self):
        read = next(iter(self.doc["reads"]))
        write = next(iter(self.doc["writes"]))
        for case in ("duplicate", "stale", "balance", "overlap", "missing", "extra",
                     "flag", "bool", "claim", "refund", "other-observation"):
            doc = copy.deepcopy(self.doc)
            if case == "stale":
                doc["checkpoint"]["runtimeId"] = "0"*64
            elif case == "balance":
                doc["writes"][write]["returnedBytes"] += 1
            elif case == "overlap":
                doc["writes"][read] = dict(doc["writes"][write])
            elif case == "missing":
                del doc["reads"][read]
            elif case == "extra":
                doc["reads"]["other"] = dict(doc["reads"][read])
            elif case == "flag":
                doc["settlementEligible"] = True
            elif case == "bool":
                doc["reads"][read]["claimedBytes"] = True
            elif case == "claim":
                doc["reads"][read]["claimedBytes"] = 71
            raw = self.f.raw(doc)
            if case == "duplicate":
                raw = b'{"version":1,' + raw[1:]
            payload = json.loads(self.binding)["payload"]
            payload["archiveSha256"] = hashlib.sha256(raw).hexdigest()
            if case == "refund":
                payload["refundableBytes"] = 1
            if case == "other-observation":
                payload["observationSha256"] = "f"*64
            signed = self.f.raw(self.f.sign(payload, audit.DOMAIN))
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.verify(raw_archive=raw, raw_binding=signed)


if __name__ == "__main__":
    unittest.main()
