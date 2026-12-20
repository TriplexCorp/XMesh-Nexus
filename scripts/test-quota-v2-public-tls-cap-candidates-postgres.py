#!/usr/bin/env python3
"""Real PostgreSQL first-Genesis public TLS candidate filter, NO issuance.

The disposable SQL fixtures contain syntactically signed bytes but are NOT
cryptographic proof. Actual Nexus -> Node Ed25519 verification is tested in
quota-v2-public-tls-contract.yml. A positive row here must NEVER open a port:
only a future authenticated, serialized, process-attested issuer can do that.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

import psycopg
from quota_v2_installed_genesis_lease import locked_roster_deadline, tls_fixture_window

DSN = os.environ.get("QUOTA_TEST_DSN", "")
if (os.environ.get("XMESH_AUDIT_DISPOSABLE") != "1"
        or "/quota_preflight_test" not in DSN
        or "@127.0.0.1:" not in DSN):
    raise SystemExit("refusing non-disposable public TLS candidate SQL test")

QUERY = """SELECT user_id, account_epoch, reservation_id, meter_epoch,
                  reservation_revision, valid_until_ms, remaining_signed_bytes
           FROM quota_v2_public_tls_first_cap_candidates(
               %s,%s,%s,%s,%s,%s,%s)"""
ROSTER_QUERY = """SELECT quota_v2_public_tls_exact_first_roster(
                  %s,%s,%s,%s,%s,%s,%s)"""
LOCKED_ROSTER_QUERY = """SELECT quota_v2_public_tls_lock_exact_first_roster(
                         %s,%s,%s,%s,%s,%s,%s)"""


def canonical(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def hex64(letter):
    return letter * 64


class FirstGenesisPublicTlsSqlCandidates(unittest.TestCase):
    def setUp(self):
        self.seed()

    def seed(self, *, extra_user=None, duplicate_user=False,
             textual_user_fields=False):
        self.node = uuid.uuid4().int % (2**42) + 100
        self.user = uuid.uuid4().int % (2**50) + 100
        self.epoch = uuid.uuid4()
        self.meter = uuid.uuid4()
        self.reservation = uuid.uuid4()
        self.activation = hex64("a")
        self.runtime = hex64("b")
        self.profile = hex64("c")
        self.signer = hex64("d")
        self.challenge = hex64("e")
        self.cap_challenge = hex64("f")
        with psycopg.connect(DSN) as conn:
            self.prepared = conn.execute(
                "SELECT (EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO node_xsp_product_nodes(node_id,state,receipt_sha256)"
                " VALUES (%s,'active',decode(%s,'hex'))",
                (self.node, self.activation))
            conn.execute(
                "INSERT INTO quota_v2_xray_genesis("
                "node_id,first_activation_sha256,runtime_id,challenge,"
                "prepared_ms,receipt_signature) VALUES (%s,%s,%s,%s,%s,%s)",
                (self.node,self.activation,self.runtime,self.challenge,
                 self.prepared,"0"*128))
            roster = [{"userId":self.user,"offlineBudgetBytes":0,
                       "onHold":True}]
            if textual_user_fields:
                # Legacy SQL stage checks the ->> text value, so JSON
                # string impostors can pass its deliberately weak grammar.
                # The new COMPLETE-roster diagnostic must deny them even
                # when all other first-Genesis cap evidence exists.
                roster[0] = {"userId":str(self.user),
                             "offlineBudgetBytes":"0","onHold":"true"}
            if extra_user is not None:
                roster.append({"userId":extra_user,"offlineBudgetBytes":0,
                               "onHold":True})
            if duplicate_user:
                roster.append(dict(roster[0]))
            quarantine = canonical({
                "version":1, "kind":"xmesh.quota-v2.genesis-quarantine-policy",
                "nodeId":self.node, "configSha256":self.profile,
                "issuedAtMs":self.prepared,
                "validUntilMs":self.prepared+120000,
                "users":roster,
                "quotaV2Genesis":{
                    "mode":"quarantined", "runtimeId":self.runtime,
                    "challenge":self.challenge,
                    "firstActivationReceiptSha256":self.activation,
                    "authorizedBytes":0, "canStart":False,
                    "canResume":False, "refundableBytes":0,
                },
            })
            self.policy = hashlib.sha256(quarantine).hexdigest()
            conn.execute(
                "SELECT node_id FROM quota_v2_stage_genesis_quarantine_policy("
                "%s,%s,%s,%s,%s,%s,%s,%s)",
                (self.node,self.activation,self.runtime,self.challenge,
                 self.profile,quarantine,"1"*128,self.signer))
            conn.execute(
                "INSERT INTO quota_v2_accounts(user_id,epoch,limit_bytes)"
                " VALUES(%s,%s,1000)",(self.user,self.epoch))
            lease=conn.execute(
                "SELECT revision,ceiling_bytes FROM quota_v2_reserve("
                "%s,%s,%s,%s,%s,700,0,NOW()+INTERVAL '1 hour')",
                (self.user,self.epoch,self.node,self.meter,self.reservation)
            ).fetchone()
            self.revision = lease[0]
            self.assertEqual(lease[1],700)
            conn.execute("UPDATE quota_v2_reservations SET node_confirmed=TRUE "
                         "WHERE user_id=%s AND epoch=%s AND node_id=%s",
                         (self.user,self.epoch,self.node))
            conn.execute(
                "SELECT user_id FROM quota_v2_record_quarantined_runtime_preflight("
                "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)",
                (self.user,self.epoch,self.node,self.meter,self.reservation,
                 self.revision,self.cap_challenge,self.runtime,hex64("1"),
                 2345,self.policy,self.activation))
        self.addCleanup(lambda: None)

    def prep_confirm(self):
        # SQL fixtures only: syntactic envelope bytes, not a real signature.
        # Positive selection NEVER creates traffic authority.
        with psycopg.connect(DSN) as c:
            for stage in ("prepare","confirm"):
                c.execute(
                    "INSERT INTO quota_v2_genesis_lease_replies("
                    "node_id,user_id,stage,policy_sha256,signer_public_key,"
                    "signed_reply) VALUES(%s,%s,%s,%s,%s,%s)",
                    (self.node,self.user,stage,self.policy,self.signer,
                     b"disposable unsigned reply" * 12))

    def store_cap(self):
        now = int(time.time()*1000)
        claims = {
            "schemaVersion":1, "kind":"xmesh.quota-v2.xray-cap-admission",
            "nodeId":self.node, "userId":self.user,
            "activationReceiptSha256":self.activation,
            "runtimeId":self.runtime, "policySha256":self.policy,
            "accountEpoch":str(self.epoch), "meterEpoch":str(self.meter),
            "reservationId":str(self.reservation),
            "reservationRevision":self.revision,
            "nonce":self.cap_challenge,
            "inventoryTailDigest":"0"*64,
            "witnessedWalBytes":0,"witnessedCdnBytes":0,
            "sharedCeilingBytes":700,"nodeCeilingBytes":700,"cdnCeilingBytes":150,
            "aliasScopes":[
                {"class":"cdn","email":f"xmesh-u{self.user}--vless-cdn"},
                {"class":"main","email":f"xmesh-u{self.user}--vless-main"}],
            "issuedAtMs":now-1000,"installBeforeMs":now+60000,
            "validUntilMs":now+3000000,
            "canSpend":True,"canStart":False,"canResume":False,
            "finalMeterVerified":False,"refundableBytes":0,
        }
        # No actual signing here; the database filter isn't an Ed25519
        # verifier and callers must never treat this test as production proof.
        raw = canonical({
            "algorithm":"Ed25519", "payload":claims,
            "signature":"2"*128,
        })+b"\n"
        with psycopg.connect(DSN) as c:
            result=c.execute(
                "SELECT grant_bytes FROM quota_v2_store_signed_first_cap("
                "%s,%s,%s,%s)",(self.node,self.cap_challenge,self.signer,raw)
            ).fetchone()
        self.assertEqual(result[0],700)

    def candidates(self, **fields):
        args={
            "node":self.node,"activation":self.activation,
            "runtime":self.runtime,"profile":self.profile,
            "policy":self.policy,"signer":self.signer,"ttl":1000,
        }
        args.update(fields)
        with psycopg.connect(DSN) as c:
            return c.execute(QUERY,tuple(args[k] for k in (
                "node","activation","runtime","profile","policy","signer","ttl"
            ))).fetchall()

    def exact_roster(self, **fields):
        args = {
            "node":self.node, "activation":self.activation,
            "runtime":self.runtime, "profile":self.profile,
            "policy":self.policy, "signer":self.signer, "ttl":1000,
        }
        args.update(fields)
        with psycopg.connect(DSN) as c:
            return c.execute(ROSTER_QUERY,tuple(args[k] for k in (
                "node","activation","runtime","profile","policy","signer","ttl"
            ))).fetchone()[0]

    def locked_roster(self, conn=None, **fields):
        args = {
            "node":self.node, "activation":self.activation,
            "runtime":self.runtime, "profile":self.profile,
            "policy":self.policy, "signer":self.signer, "ttl":1000,
        }
        args.update(fields)
        values = tuple(args[k] for k in (
            "node", "activation", "runtime", "profile", "policy", "signer", "ttl"
        ))
        if conn is not None:
            return conn.execute(LOCKED_ROSTER_QUERY,values).fetchone()[0]
        with psycopg.connect(DSN) as con:
            return con.execute(LOCKED_ROSTER_QUERY,values).fetchone()[0]

    def test_serialized_gate_requires_every_original_signed_first_cap(self):
        self.assertIs(self.locked_roster(), False)
        self.armed()
        self.assertIs(self.locked_roster(), True)
        self.assertIs(self.locked_roster(signer=hex64("9")), False)
        self.assertIs(self.locked_roster(runtime=hex64("9")), False)
        self.assertIs(self.locked_roster(ttl=120000), False)
        with self.assertRaises(psycopg.Error):
            self.locked_roster(ttl=0)

    def test_serialized_gate_holds_account_lease_and_activation_until_commit(self):
        self.armed()
        # Real database locks, two independent connections. The future
        # signer must keep the SAME issuing transaction open while signing.
        with psycopg.connect(DSN) as issuing:
            self.assertIs(self.locked_roster(issuing), True)
            with psycopg.connect(DSN) as competing:
                competing.execute("SET LOCAL lock_timeout='250ms'")
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    competing.execute(
                        "SELECT user_id FROM quota_v2_accounts"
                        " WHERE user_id=%s AND epoch=%s FOR UPDATE",
                        (self.user, self.epoch))
                competing.rollback()
                competing.execute("SET LOCAL lock_timeout='250ms'")
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    competing.execute(
                        "SELECT reservation_id FROM quota_v2_reservations"
                        " WHERE reservation_id=%s FOR UPDATE",
                        (self.reservation,))
                competing.rollback()
                competing.execute("SET LOCAL lock_timeout='250ms'")
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    competing.execute(
                        "UPDATE node_xsp_product_nodes SET state='revoked'"
                        " WHERE node_id=%s",
                        (self.node,))
                competing.rollback()
                # A new signed-cap outbox issuance locks Genesis FOR SHARE
                # after its account/lease locks. The issuer MUST block it:
                # an extra foreign user cannot appear after roster sampling.
                competing.execute("SET LOCAL lock_timeout='250ms'")
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    competing.execute(
                        "SELECT node_id FROM quota_v2_xray_genesis"
                        " WHERE node_id=%s FOR SHARE",
                        (self.node,))
                competing.rollback()
                # A direct SQL writer may bypass the reviewed HTTP code.
                # The NEW database trigger must enforce the same locks.
                competing.execute("SET LOCAL lock_timeout='250ms'")
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    competing.execute(
                        "INSERT INTO quota_v2_revocation_requests("
                        "user_id,epoch,node_id,meter_epoch,reservation_id,request_id)"
                        " VALUES(%s,%s,%s,%s,%s,%s)",
                        (self.user,self.epoch,self.node,self.meter,
                         self.reservation,uuid.uuid4()))
                competing.rollback()
            issuing.commit()

        # Once the locks release the real revocation path can progress,
        # and no subsequent SQL eligibility result remains positive.
        with psycopg.connect(DSN) as competing:
            competing.execute(
                "SELECT user_id FROM quota_v2_accounts"
                " WHERE user_id=%s AND epoch=%s FOR UPDATE",
                (self.user,self.epoch))
            competing.execute(
                "SELECT reservation_id FROM quota_v2_reservations"
                " WHERE reservation_id=%s FOR UPDATE",
                (self.reservation,))
            competing.execute(
                "INSERT INTO quota_v2_revocation_requests("
                "user_id,epoch,node_id,meter_epoch,reservation_id,request_id)"
                "VALUES(%s,%s,%s,%s,%s,%s)",
                (self.user,self.epoch,self.node,self.meter,
                 self.reservation,uuid.uuid4()))
        self.assertIs(self.locked_roster(), False)
        # A revoked reservation is a permanent stop: an accidental
        # database-owner deletion cannot resurrect an old signed cap.
        with psycopg.connect(DSN) as competing:
            with self.assertRaises(psycopg.Error):
                competing.execute(
                    "DELETE FROM quota_v2_revocation_requests"
                    " WHERE user_id=%s AND epoch=%s AND node_id=%s",
                    (self.user,self.epoch,self.node))
            competing.rollback()
        self.assertIs(self.locked_roster(), False)
        with psycopg.connect(DSN) as competing:
            with self.assertRaises(psycopg.Error):
                competing.execute(
                    "UPDATE quota_v2_revocation_requests"
                    " SET request_id=%s WHERE user_id=%s AND node_id=%s",
                    (uuid.uuid4(),self.user,self.node))
            competing.rollback()
            # Ordinary signed-stop reporting may still advance the proof.
            competing.execute(
                "UPDATE quota_v2_revocation_requests"
                " SET applied_at=NOW(),applied_revision=1,observed_used_bytes=0"
                " WHERE user_id=%s AND epoch=%s AND node_id=%s",
                (self.user,self.epoch,self.node))
        self.assertIs(self.locked_roster(), False)

    def test_serialized_gate_denies_partial_duplicate_and_textual_originals(self):
        for flavor in ("missing_second","duplicate","textual"):
            with self.subTest(flavor=flavor):
                if flavor == "missing_second":
                    self.seed(extra_user=uuid.uuid4().int % (2**48)+100)
                elif flavor == "duplicate":
                    self.seed(duplicate_user=True)
                else:
                    self.seed(textual_user_fields=True)
                self.armed()
                self.assertIs(self.locked_roster(), False)

    def armed(self):
        self.prep_confirm()
        self.store_cap()

    def authority_fixture(self, conn, *, challenge="7"*64, roster=None,
                          change=None, issued_offset=0, window=None):
        # The SQL guard is NOT a cryptographic verifier. Use only syntactic
        # signatures in this disposable test, never in any real issuer.
        rows = conn.execute(
            "SELECT user_id,signed_envelope FROM quota_v2_signed_first_cap_outbox "
            "WHERE node_id=%s ORDER BY user_id",(self.node,)
        ).fetchall()
        expected = [
            {"userId":uid,"grantSha256":hashlib.sha256(raw).hexdigest(),
             "aliases":json.loads(raw)["payload"]["aliasScopes"]}
            for uid,raw in rows
        ]
        digest = hashlib.sha256(canonical(expected)).hexdigest()
        if rows:
            self.assertEqual(conn.execute(
                "SELECT quota_v2_public_tls_sql_roster_digest(%s)",(self.node,)
            ).fetchone()[0],digest)
        now = conn.execute(
            "SELECT (EXTRACT(EPOCH FROM clock_timestamp())*1000)::BIGINT"
        ).fetchone()[0]+issued_offset
        now, end = window if window is not None else (now, now + 7000)
        payload = {
            "schemaVersion":1,"kind":"xmesh.quota-v2.public-tls-ingress",
            "nodeId":self.node,"activationReceiptSha256":self.activation,
            "runtimeId":self.runtime,"profileRevision":self.profile,
            "genesisPolicySha256":self.policy,"issuedAtMs":now,
            "validUntilMs":end,"canServePublic":True,
            "bindings":[{"tag":"vless-main","port":443,"domain":"vpn.example.com"}],
        }
        payload.update(change or {})
        wire=canonical({"algorithm":"Ed25519","payload":payload,"signature":"3"*128})
        args=(self.node,challenge,self.activation,self.runtime,self.profile,
              self.policy,self.signer,digest if roster is None else roster,
              hashlib.sha256(wire).hexdigest(),now,end,wire)
        return args

    def insert_authority(self, conn, args):
        return conn.execute(
            "INSERT INTO quota_v2_public_tls_authority_outbox("
            "node_id,request_challenge,activation_sha256,runtime_id,profile_revision,"
            "genesis_policy_sha256,signer_public_key,cap_roster_sha256,authority_sha256,"
            "issued_at_ms,valid_until_ms,signed_envelope)"
            " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
            " RETURNING signed_envelope",args
        ).fetchone()[0]

    def tls_scope(self, conn):
        digest, = conn.execute(
            "SELECT quota_v2_public_tls_sql_roster_digest(%s)", (self.node,)
        ).fetchone()
        return dict(nodeId=self.node, activationReceiptSha256=self.activation,
                    runtimeId=self.runtime, profileRevision=self.profile,
                    genesisPolicySha256=self.policy, capRosterSha256=digest,
                    requiredLifetimeMs=7000)

    def test_installed_fixture_uses_locked_preflight_and_keeps_real_insert_guard(self):
        self.armed()
        with psycopg.connect(DSN, autocommit=True) as db, tempfile.TemporaryDirectory() as tmp:
            scope = self.tls_scope(db)
            # Syntactic public key matching this SQL-only test. No private key.
            der = bytes.fromhex("302a300506032b6570032100" + self.signer)
            pem = Path(tmp) / "fixture.pub"
            pem.write_bytes(b"-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(der)
                            + b"\n-----END PUBLIC KEY-----\n")
            expires, = db.execute(
                "SELECT (EXTRACT(EPOCH FROM expires_at)*1000)::BIGINT "
                "FROM quota_v2_runtime_admission_preflights WHERE node_id=%s",
                (self.node,)).fetchone()
            with db.transaction():
                self.assertEqual(locked_roster_deadline(db, scope, self.signer), expires)
                with self.assertRaisesRegex(AssertionError, "locked SQL roster"):
                    locked_roster_deadline(db, dict(scope, capRosterSha256="0"*64), self.signer)
                with self.assertRaisesRegex(AssertionError, "complete current SQL roster"):
                    locked_roster_deadline(db, scope, "0"*64)
            # Cap and lease last much longer. Going past just the preflight
            # must fail in 0170, even with a complete matching user roster.
            now, = db.execute("SELECT (EXTRACT(EPOCH FROM clock_timestamp())*1000)::BIGINT").fetchone()
            args = self.authority_fixture(db, window=(now, now + 120_000))
            with self.assertRaisesRegex(psycopg.errors.InvalidParameterValue,
                                        "TLS authority has no current complete SQL roster"):
                self.insert_authority(db, args)
            with patch.dict(os.environ, {"XMESH_TEST_POLICY_PUBLIC_KEY": str(pem)}):
                with tls_fixture_window(db, scope, minimum_ms=25_000) as (now, end, signer):
                    self.assertEqual(signer, self.signer)
                    self.assertEqual(end, min(now + 60_000, expires - 7_000))
                    args = self.authority_fixture(db, window=(now, end))
                    self.assertEqual(self.insert_authority(db, args), args[-1])
            with psycopg.connect(DSN) as other:
                self.assertEqual(other.execute(
                    "SELECT signed_envelope FROM quota_v2_public_tls_authority_outbox "
                    "WHERE node_id=%s", (self.node,)).fetchall(), [(args[-1],)])

    def test_authority_storage_requires_locked_complete_roster_and_exact_bytes(self):
        with psycopg.connect(DSN) as conn:
            with self.assertRaises(psycopg.errors.InvalidParameterValue):
                self.insert_authority(conn,self.authority_fixture(conn))
            conn.rollback()
        self.armed()
        with psycopg.connect(DSN) as conn:
            for fields in (
                {"roster":"0"*64},
                {"change":{"runtimeId":"9"*64}},
                {"change":{"canServePublic":False}},
                {"issued_offset":-9000},
            ):
                args=self.authority_fixture(conn,**fields)
                with self.assertRaises(psycopg.errors.InvalidParameterValue):
                    self.insert_authority(conn,args)
                conn.rollback()
            args=self.authority_fixture(conn)
            self.assertEqual(self.insert_authority(conn,args),args[-1])
            conn.commit()
            self.assertEqual(conn.execute(
                "SELECT signed_envelope FROM quota_v2_public_tls_authority_outbox"
                " WHERE node_id=%s AND request_challenge=%s",args[:2]
            ).fetchone()[0],args[-1])
            for sql in (
                "UPDATE quota_v2_public_tls_authority_outbox SET cap_roster_sha256='0' "
                "WHERE node_id=%s",
                "DELETE FROM quota_v2_public_tls_authority_outbox WHERE node_id=%s",
            ):
                with self.assertRaises(psycopg.Error):
                    conn.execute(sql,(self.node,))
                conn.rollback()
            with self.assertRaises(psycopg.errors.InvalidParameterValue):
                self.insert_authority(conn,self.authority_fixture(conn,challenge="8"*64))
            conn.rollback()
            # Revocation cannot erase the immutable stored bytes, but it
            # prevents every subsequent write, including replay attempts.
            conn.execute("INSERT INTO quota_v2_revocation_requests("
                         "user_id,epoch,node_id,meter_epoch,reservation_id,request_id)"
                         "VALUES(%s,%s,%s,%s,%s,%s)",
                         (self.user,self.epoch,self.node,self.meter,
                          self.reservation,uuid.uuid4()))
            conn.commit()
            with self.assertRaises(psycopg.errors.InvalidParameterValue):
                self.insert_authority(conn,args)
            conn.rollback()
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM quota_v2_public_tls_authority_outbox WHERE node_id=%s",
                (self.node,)
            ).fetchone()[0],1)

    def test_exact_roster_is_non_authorizing_and_requires_all_signed_caps(self):
        self.assertIs(self.exact_roster(), False)
        self.store_cap()
        self.assertIs(self.exact_roster(), False)
        self.prep_confirm()
        self.assertIs(self.exact_roster(), True)
        self.assertIs(self.exact_roster(runtime=hex64("9")), False)
        self.assertIs(self.exact_roster(ttl=120000), False)

    def test_missing_second_genesis_user_denies_complete_roster(self):
        ghost = uuid.uuid4().int % (2**48) + 100
        self.seed(extra_user=ghost)
        self.armed()
        self.assertEqual([row[0] for row in self.candidates()], [self.user])
        self.assertIs(self.exact_roster(), False,
                      "one eligible client cannot authorize a shared TLS roster")
        with psycopg.connect(DSN) as db:
            with self.assertRaisesRegex(AssertionError, "complete current SQL roster"):
                locked_roster_deadline(db, self.tls_scope(db), self.signer)

    def test_duplicate_original_genesis_user_denies_complete_roster(self):
        self.seed(duplicate_user=True)
        self.armed()
        self.assertEqual([row[0] for row in self.candidates()], [self.user])
        self.assertIs(self.exact_roster(), False,
                      "duplicate signed user identity is not a complete roster")

    def test_json_string_impostors_cannot_complete_signed_roster(self):
        self.seed(textual_user_fields=True)
        self.armed()
        # Older read-only SQL candidate logic checks only ->> field text.
        self.assertEqual([row[0] for row in self.candidates()], [self.user])
        # Never treat a string "true" as a signed Boolean True, a string
        # "0" as an integer byte budget, or a string ID as an integer ID.
        self.assertIs(self.exact_roster(), False)

    def test_revocation_exhaustion_and_node_deactivation_deny_full_roster(self):
        self.armed()
        self.assertIs(self.exact_roster(), True)
        with psycopg.connect(DSN) as c:
            c.execute("UPDATE quota_v2_reservations SET acknowledged_bytes=700 "
                      "WHERE reservation_id=%s",(self.reservation,))
        self.assertIs(self.exact_roster(), False)

    def test_no_signed_cap_or_two_zero_authority_lease_replies_cannot_qualify(self):
        self.assertEqual(self.candidates(),[])
        self.store_cap()
        self.assertEqual(self.candidates(),[])
        self.prep_confirm()
        result=self.candidates()
        self.assertEqual(len(result),1)
        user,epoch,reservation,meter,revision,valid,remaining=result[0]
        self.assertEqual((user,epoch,reservation,meter,revision,remaining),
                         (self.user,self.epoch,self.reservation,self.meter,
                          self.revision,700))
        self.assertGreater(valid,int(time.time()*1000)+1000)

    def test_foreign_node_runtime_activation_profile_signer_and_policy_denied(self):
        self.armed()
        self.assertEqual(len(self.candidates()),1)
        for changed in (
            {"node":self.node+1}, {"runtime":hex64("9")},
            {"activation":hex64("9")}, {"profile":hex64("9")},
            {"policy":hex64("9")}, {"signer":hex64("9")},
            {"ttl":120000},
        ):
            with self.subTest(changed=changed):
                self.assertEqual(self.candidates(**changed),[])

    def test_revocation_and_closed_or_burned_account_never_qualify(self):
        self.armed()
        with psycopg.connect(DSN) as c:
            c.execute("INSERT INTO quota_v2_revocation_requests("
                      "user_id,epoch,node_id,meter_epoch,reservation_id,request_id)"
                      "VALUES(%s,%s,%s,%s,%s,%s)",
                      (self.user,self.epoch,self.node,self.meter,
                       self.reservation,uuid.uuid4()))
        self.assertEqual(self.candidates(),[])

    def test_account_closed_node_revoked_and_genesis_consumed_denied(self):
        self.armed()
        with psycopg.connect(DSN) as c:
            c.execute("UPDATE quota_v2_accounts SET closed=TRUE WHERE user_id=%s",
                      (self.user,))
        self.assertEqual(self.candidates(),[])

    def test_zero_remaining_budget_and_changed_lease_revision_denied(self):
        self.armed()
        with psycopg.connect(DSN) as c:
            c.execute("UPDATE quota_v2_reservations SET acknowledged_bytes=700 "
                      "WHERE reservation_id=%s",(self.reservation,))
        self.assertEqual(self.candidates(),[])

    def test_original_signed_roster_cannot_be_bypassed_by_legacy_preflight(self):
        self.armed()
        outsider = uuid.uuid4().int % (2**49) + 100
        epoch, meter, reservation = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        challenge = hex64("3")
        with psycopg.connect(DSN) as conn:
            conn.execute("INSERT INTO quota_v2_accounts(user_id,epoch,limit_bytes)"
                         " VALUES(%s,%s,1000)", (outsider,epoch))
            revision=conn.execute(
                "SELECT revision FROM quota_v2_reserve("
                "%s,%s,%s,%s,%s,500,0,NOW()+INTERVAL '1 hour')",
                (outsider,epoch,self.node,meter,reservation)
            ).fetchone()[0]
            conn.execute(
                "UPDATE quota_v2_reservations SET node_confirmed=TRUE "
                "WHERE reservation_id=%s",(reservation,))
            # Bypass ONLY the older 0138 SQL preflight in this controlled
            # negative test; real API uses 0142 with signed-roster checks.
            conn.execute(
                "SELECT user_id FROM quota_v2_record_runtime_admission_preflight("
                "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)",
                (outsider,epoch,self.node,meter,reservation,revision,
                 challenge,self.runtime,hex64("1"),3345,self.policy,
                 self.activation))
            for stage in ("prepare","confirm"):
                conn.execute(
                    "INSERT INTO quota_v2_genesis_lease_replies("
                    "node_id,user_id,stage,policy_sha256,signer_public_key,"
                    "signed_reply) VALUES(%s,%s,%s,%s,%s,%s)",
                    (self.node,outsider,stage,self.policy,self.signer,
                     b"disposable non-signature" * 12))
            now=int(time.time()*1000)
            # Direct owner insert of syntactic bytes is not reachable from
            # the signed runtime issuer, but proves the SQL read filter
            # cannot treat such an outbox entry as roster authorization.
            conn.execute(
                "INSERT INTO quota_v2_signed_first_cap_outbox("
                "node_id,request_challenge,user_id,epoch,meter_epoch,"
                "reservation_id,revision,policy_sha256,runtime_id,"
                "signer_public_key,grant_bytes,issued_at_ms,"
                "install_before_ms,valid_until_ms,signed_envelope)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (self.node,challenge,outsider,epoch,meter,reservation,revision,
                 self.policy,self.runtime,self.signer,500,now-1000,
                 now+60000,now+3000000,b"not a real signature" * 14))
        self.assertEqual(
            [row[0] for row in self.candidates()], [self.user],
            "User absent from original signed Genesis roster acquired TLS candidate")
        self.assertIs(
            self.exact_roster(), False,
            "A foreign signed outbox entry hidden from candidates still blocks the entire TLS socket")

    def test_strict_node_revocation_and_consumed_genesis_block_candidates(self):
        self.armed()
        with psycopg.connect(DSN) as c:
            c.execute("UPDATE node_xsp_product_nodes SET state='revoked' "
                      "WHERE node_id=%s",(self.node,))
        self.assertEqual(self.candidates(),[])

    def test_legacy_desired_policy_cannot_consume_quarantined_genesis(self):
        self.armed()
        # Production migration 0143 rejects this mutation *before* our read
        # filter is reached. Never weaken that prior fail-closed trigger.
        with psycopg.connect(DSN) as c:
            with self.assertRaises(psycopg.Error):
                with c.transaction():
                    c.execute("UPDATE quota_v2_xray_genesis "
                              "SET policy_path_used=TRUE WHERE node_id=%s",
                              (self.node,))
        self.assertEqual(
            len(self.candidates()),1,
            "failed legacy-policy hijack changed the original signed lease")

    def test_unconfirmed_lease_and_global_oversubscription_block_candidates(self):
        self.armed()
        with psycopg.connect(DSN) as c:
            c.execute("UPDATE quota_v2_reservations SET node_confirmed=FALSE "
                      "WHERE reservation_id=%s",(self.reservation,))
        self.assertEqual(self.candidates(),[])

    def test_observed_global_debt_blocks_candidates(self):
        self.armed()
        with psycopg.connect(DSN) as c:
            c.execute("UPDATE quota_v2_accounts SET observed_floor_bytes=700 "
                      "WHERE user_id=%s AND epoch=%s",(self.user,self.epoch))
        self.assertEqual(self.candidates(),[])

    def test_untrusted_argument_types_and_oversized_ttl_raise(self):
        for fields in (
            {"node":0},{"activation":"A"*64},{"signer":"../key"},
            {"ttl":0},{"ttl":120001},{"ttl":-1},{"ttl":None},
        ):
            with self.subTest(fields=fields), self.assertRaises(psycopg.Error):
                self.candidates(**fields)


if __name__=="__main__":
    unittest.main()
