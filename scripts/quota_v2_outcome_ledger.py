"""Offline Nexus outcome ledger. Never authorizes settlement or sends a response."""
import psycopg

import quota_v2_outcome_audit as audit


def record(dsn, raw_archive, raw_binding, raw_observation, raw_stop,
           public_key, scope, roster, *, replay_only):
    """Use trusted Nexus scope, roster and key. Return only after commit.

    A retry may never recreate missing history. Concurrent initial deliveries
    serialize on the same lease. Every delivery passes full signature checks.
    """
    if type(replay_only) is not bool:
        raise ValueError("explicit replay mode required")
    scope = dict(scope)
    report = audit.verify(raw_archive, raw_binding, raw_observation, raw_stop,
                          public_key, scope, roster)
    identity = tuple(scope[k] for k in ("userId", "epoch", "nodeId", "meterEpoch"))
    request = (scope["reservationId"], scope["revocationId"], scope["revision"])
    total = report["observedRawBytesForAudit"]
    digest = report["outcomeReplaySha256"]
    with psycopg.connect(dsn) as db:
        db.execute("SET LOCAL synchronous_commit = on")
        db.execute("SET LOCAL lock_timeout = '5s'")
        lease = db.execute("""
            SELECT 1 FROM public.quota_v2_reservations AS r
            JOIN public.quota_v2_revocation_requests AS q
              USING (user_id, epoch, node_id, meter_epoch, reservation_id)
            WHERE r.user_id=%s AND r.epoch=%s AND r.node_id=%s AND r.meter_epoch=%s
              AND r.reservation_id=%s AND q.request_id=%s AND q.applied_revision=%s
              AND q.applied_at IS NOT NULL AND r.node_confirmed IS TRUE
              AND q.observed_used_bytes=%s
            FOR UPDATE OF r, q
        """, identity + request + (total,)).fetchone()
        if lease is None:
            raise ValueError("no matching applied revocation")
        prior = db.execute("""
            SELECT reservation_id::text, request_id::text, revision, observed_used_bytes, replay_sha256
            FROM public.quota_v2_outcome_anchors
            WHERE user_id=%s AND epoch=%s AND node_id=%s AND meter_epoch=%s
        """, identity).fetchone()
        if prior is None:
            if replay_only:
                raise ValueError("missing outcome history")
            db.execute("""
                INSERT INTO public.quota_v2_outcome_anchors
                    (user_id, epoch, node_id, meter_epoch, reservation_id,
                     request_id, revision, observed_used_bytes, replay_sha256)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, identity + request + (total, digest))
        elif prior != request + (total, digest):
            raise ValueError("conflicting signed outcome replay")
    return dict(report, firstRecorded=prior is None)
