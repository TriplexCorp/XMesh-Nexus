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

# Keep the new Node signer separate from the older pinned stop-chain fixture.
ISSUE = """
import sys
from pathlib import Path
sys.path[:0] = ["tests", "experiments/xray-dataplane-fence"]
from quota_v2_outcome_binding import bind
a, o, pub, key = map(Path, sys.argv[1:])
sys.stdout.buffer.write(bind(a.read_bytes(), o.read_bytes(), 27, pub, key))
"""


class OutcomeAuditTests(unittest.TestCase):
    def setUp(self):
        f = fixture.IndependentStopAuditTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.obs, self.stop = f.raw(f.observation), f.raw(f.stop)
        self.cp = f.observation["payload"]["checkpoint"]
        self.doc = {"version": 1, "settlementEligible": False, "checkpoint": self.cp,
                    "reads": {}, "writes": {}}
        for row in self.cp["inboundMeters"]:
            prefix = "user>>>" + row["email"] + ">>>traffic>>>"
            self.doc["reads"][prefix + "uplink"] = {
                "chargedBytes": row["uplinkBytes"], "claimedBytes": row["uplinkBytes"]-3, "invalid": False}
            self.doc["writes"][prefix + "downlink"] = {
                "returnedBytes": row["downlinkBytes"]-4, "uncertainBytes": 4, "invalid": False}
        self.archive = f.raw(self.doc).replace(b">", b"\\u003e")
        a, o = f.root / "archive", f.root / "obs"
        a.write_bytes(self.archive)
        o.write_bytes(self.obs)
        self.binding = subprocess.check_output(
            [sys.executable, "-I", "-c", ISSUE, a, o, f.pub, f.key],
            cwd=fixture.ROOT / ".ci-outcome-node", timeout=15)

    def verify(self, **changes):
        args = dict(raw_archive=self.archive, raw_binding=self.binding, raw_observation=self.obs,
                    raw_stop=self.stop, public_key=self.f.pub, scope=fixture.SCOPE,
                    roster=fixture.EXPECTED_INBOUND_ROSTER)
        return audit.verify(**dict(args, **changes))

    def test_detached_binding_and_exact_replay(self):
        result = self.verify()
        self.assertEqual(self.verify(), result)
        self.assertEqual(result["unclaimedReadBytesForAudit"], 6)
        self.assertEqual(result["uncertainWriteBytesForAudit"], 8)
        self.assertEqual(result["observedRawBytesForAudit"], 140)
        for key in ("finalMeterVerified", "settlementEligible", "applicationDeliveryVerified"):
            self.assertIs(result[key], False)
        self.assertEqual(result["refundableBytes"], 0)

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
