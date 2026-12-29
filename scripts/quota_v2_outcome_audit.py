"""Offline NONFINAL outcome audit. No SQL, transport, settlement or quota release."""
import hashlib
import json

import quota_v2_stop_chain_audit as chain

DOMAIN = b"XMESH_QUOTA_V2_NONFINAL_OUTCOME_BINDING_V1\x00"


def verify(raw_archive, raw_binding, raw_observation, raw_stop, public_key, scope, roster):
    """Authenticate the Node statement, not independent proof of peer receipt."""
    if type(raw_archive) is not bytes or not 1 <= len(raw_archive) <= 65536 or not raw_archive.endswith(b"\n"):
        raise ValueError("invalid outcome archive framing")
    report = chain.verify_nonfinal_stop_chain(
        raw_observation, raw_stop, public_key, scope, roster)
    observation = chain._decode(raw_observation)["payload"]
    binding = chain._decode(raw_binding)
    chain._envelope(binding, "outcome binding")
    expected = {
        "schemaVersion": 1, "kind": "xmesh.quota-v2.nonfinal-outcome-binding",
        "nodeId": scope["nodeId"],
        "archiveSha256": hashlib.sha256(raw_archive).hexdigest(),
        "observationSha256": hashlib.sha256(raw_observation).hexdigest(),
        "checkpointSha256": observation["checkpointSha256"],
        "finalMeterVerified": False, "settlementEligible": False, "refundableBytes": 0,
    }
    if chain._canonical(binding["payload"]) != chain._canonical(expected):
        raise ValueError("outcome binding differs from authenticated chain")
    chain._verify_ed25519(expected, binding["signature"], DOMAIN, public_key)

    # Go escapes '>' in counter names. Verify exact file bytes above before
    # decoding. The archive is never accepted as a provider of trusted scope.
    doc = json.loads(raw_archive.decode("utf-8"), object_pairs_hook=chain._pairs)
    chain._exact(doc, ("version", "checkpoint", "reads", "writes", "settlementEligible"), "archive")
    cp = observation["checkpoint"]
    if (chain._meter(doc["version"], "version") != 1 or doc["settlementEligible"] is not False or
            chain._canonical(doc["checkpoint"]) != chain._canonical(cp)):
        raise ValueError("wrong archive checkpoint or authority")
    readers, writers = doc["reads"], doc["writes"]
    if type(readers) is not dict or type(writers) is not dict or readers.keys() & writers.keys():
        raise ValueError("ambiguous counter coverage")
    totals = {f"user>>>{row['email']}>>>traffic>>>{direction}": row[direction + "Bytes"]
              for row in cp["inboundMeters"] for direction in ("uplink", "downlink")}
    unclaimed = uncertain = 0
    for name, row in readers.items():
        chain._exact(row, ("invalid", "chargedBytes", "claimedBytes"), "read")
        charge = chain._meter(row["chargedBytes"], "charged")
        claim = chain._meter(row["claimedBytes"], "claimed")
        if (row["invalid"] is not False or not name.endswith(">>>uplink") or
                totals.pop(name, None) != charge or claim > charge):
            raise ValueError("read does not reconcile to observed inbound")
        unclaimed += charge - claim
    for name, row in writers.items():
        chain._exact(row, ("invalid", "returnedBytes", "uncertainBytes"), "write")
        returned = chain._meter(row["returnedBytes"], "returned")
        unknown = chain._meter(row["uncertainBytes"], "uncertain")
        if row["invalid"] is not False or totals.pop(name, None) != returned + unknown:
            raise ValueError("write does not reconcile to observed inbound")
        uncertain += unknown
    if any(totals.values()):
        raise ValueError("missing charged counter")
    # Keep alongside the first accepted audit result in trusted caller state.
    # This fingerprint never comes from the Node as a trusted replay anchor.
    fingerprint = hashlib.sha256(chain._canonical({
        "kind": "xmesh.quota-v2.nonfinal-outcome-replay.v1",
        "binding": hashlib.sha256(raw_binding).hexdigest(),
        "stop": hashlib.sha256(raw_stop).hexdigest(),
    })).hexdigest()
    return dict(report, outcomeReplaySha256=fingerprint,
                authenticatedOutcomeArchiveSha256=expected["archiveSha256"],
                unclaimedReadBytesForAudit=unclaimed, uncertainWriteBytesForAudit=uncertain,
                applicationDeliveryVerified=False, finalMeterVerified=False,
                settlementEligible=False, refundableBytes=0)


def verify_replay(previous_sha256, raw_archive, raw_binding, raw_observation, raw_stop,
                  public_key, scope, roster):
    """Require a previously retained Nexus fingerprint for this reservation."""
    if type(previous_sha256) is not str or not chain.HEX64.fullmatch(previous_sha256):
        raise ValueError("missing trusted outcome replay fingerprint")
    current = verify(raw_archive, raw_binding, raw_observation, raw_stop, public_key, scope, roster)
    if current["outcomeReplaySha256"] != previous_sha256:
        raise ValueError("conflicting signed outcome replay")
    return current
