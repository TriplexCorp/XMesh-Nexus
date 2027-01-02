//! First-delivery audit only. Requires an independently issued scope and roster.
//! No changes to reservations, accounts or terminal settlement.
use super::{Evidence, Scope, fingerprint, sha256, validate};
use crate::quota_wal_transport::lower_hex;
use anyhow::{Context, Result, ensure};
use ed25519_dalek::VerifyingKey;
use serde_json::Value;
use sqlx::PgPool;
use uuid::Uuid;

fn fields(value: &Value, size: usize) -> Result<()> {
    ensure!(value.as_object().map(serde_json::Map::len) == Some(size));
    Ok(())
}

fn count(value: &Value) -> Result<u64> {
    let n: u64 = serde_json::from_value(value.clone())?;
    ensure!(i64::try_from(n).is_ok(), "meter overflow");
    Ok(n)
}

fn check_headers(binding: &Value, observation: &Value, stop: &Value, cp: &Value) -> Result<()> {
    fields(binding, 9)?;
    fields(observation, 13)?;
    fields(stop, 22)?;
    fields(cp, 16)?;
    ensure!(
        binding["schemaVersion"] == 1
            && binding["kind"] == "xmesh.quota-v2.nonfinal-outcome-binding"
            && observation["schemaVersion"] == 2
            && observation["kind"] == "xmesh.quota-v2.nonfinal-observation"
            && stop["schemaVersion"] == 2
            && stop["kind"] == "xmesh.quota-v2.nonfinal-stop-chain"
    );
    for flag in [
        "boundToCommittedPolicy",
        "completeSignedInboundScopeObserved",
        "liveRuntimeIndependentlyVerified",
        "monotonicLedgerFloorVerified",
    ] {
        ensure!(observation[flag] == true, "unverified observation");
    }
    count(&observation["durableAbsoluteFloorBytes"])?;
    for flag in [
        "oldPidfdExited",
        "managedContainerStopped",
        "restartDisabled",
        "durableDenyArmed",
    ] {
        ensure!(stop[flag] == true, "unverified stop");
    }
    for field in ["oldContainerId", "oldRuntimeId", "xrayJournalSha256"] {
        ensure!(stop[field].as_str().is_some_and(|s| lower_hex(s, 64)));
    }
    let started: String = serde_json::from_value(stop["oldStartedAt"].clone())?;
    ensure!(started.contains('T') && !started.starts_with("0001-01-01"));
    ensure!(
        cp["schemaVersion"] == 3
            && cp["drained"] == true
            && cp["finalMeterVerified"] == false
            && cp["refundableBytes"] == 0
            && observation["checkpointSha256"] == sha256(&serde_json::to_vec(cp)?)
    );
    Ok(())
}

fn reconcile(doc: &Value, cp: &Value, scope: &Scope, roster: &[String]) -> Result<()> {
    fields(doc, 5)?;
    ensure!(doc["version"] == 1 && doc["settlementEligible"] == false && doc["checkpoint"] == *cp);
    let reads = doc["reads"].as_object().context("reads")?;
    let writes = doc["writes"].as_object().context("writes")?;
    let rows = cp["inboundMeters"].as_array().context("rows")?;
    ensure!((1..=16).contains(&roster.len()) && rows.len() == roster.len());
    ensure!(roster.windows(2).all(|pair| pair[0] < pair[1]));
    ensure!(roster.iter().any(|email| cp["email"] == *email));
    let prefix = format!("xmesh-u{}--", scope.user_id);
    let mut matched = 0;
    let mut totals = [0_u64; 2];
    for (row, email) in rows.iter().zip(roster) {
        fields(row, 3)?;
        ensure!(email.starts_with(&prefix) && (prefix.len() + 1..=128).contains(&email.len()));
        ensure!(row["email"] == *email, "untrusted roster");
        for (i, direction) in ["uplink", "downlink"].iter().enumerate() {
            let bytes = count(&row[format!("{direction}Bytes")])?;
            totals[i] = totals[i].checked_add(bytes).context("overflow")?;
            let name = format!("user>>>{email}>>>traffic>>>{direction}");
            match (reads.get(&name), writes.get(&name)) {
                (Some(r), None) => {
                    fields(r, 3)?;
                    ensure!(i == 0 && r["invalid"] == false);
                    ensure!(count(&r["chargedBytes"])? == bytes);
                    ensure!(count(&r["claimedBytes"])? <= bytes);
                }
                (None, Some(w)) => {
                    fields(w, 3)?;
                    ensure!(w["invalid"] == false);
                    let returned = count(&w["returnedBytes"])?;
                    ensure!(returned + count(&w["uncertainBytes"])? == bytes);
                }
                (None, None) if bytes == 0 => continue,
                _ => anyhow::bail!("missing or overlapping counters"),
            }
            matched += 1;
        }
    }
    ensure!(matched == reads.len() + writes.len());
    ensure!(totals == [count(&cp["uplinkBytes"])?, count(&cp["downlinkBytes"])?]);
    Ok(())
}

async fn register(
    pool: &PgPool,
    scope: &Scope,
    roster: &[String],
    key: &VerifyingKey,
    evidence: &Evidence,
) -> Result<bool> {
    ensure!(scope.user_id > 0 && scope.node_id > 0 && scope.revision > 0);
    for id in [
        &scope.epoch,
        &scope.meter_epoch,
        &scope.reservation_id,
        &scope.revocation_id,
    ] {
        let parsed = Uuid::parse_str(id)?;
        ensure!(!parsed.is_nil() && parsed.to_string() == *id);
    }
    let total = validate(evidence, key, scope)?;
    let raw = std::str::from_utf8(&evidence.archive)?;
    ensure!(raw.ends_with('\n'));
    // Reject duplicate members recursively, including escaped counter names,
    // before decoding the Go archive into a map. Envelopes are canonical.
    let unique: bool = sqlx::query_scalar("SELECT $1::text IS JSON OBJECT WITH UNIQUE KEYS")
        .bind(raw)
        .fetch_one(pool)
        .await?;
    ensure!(unique, "ambiguous archive");
    let archive: Value = serde_json::from_str(raw)?;
    let observed: Value = serde_json::from_slice(&evidence.observation)?;
    let binding: Value = serde_json::from_slice(&evidence.binding)?;
    let stop: Value = serde_json::from_slice(&evidence.stop)?;
    let cp = &observed["payload"]["checkpoint"];
    check_headers(
        &binding["payload"],
        &observed["payload"],
        &stop["payload"],
        cp,
    )?;
    reconcile(&archive, cp, scope, roster)?;
    insert(pool, scope, total, &fingerprint(evidence)?).await
}

async fn insert(pool: &PgPool, scope: &Scope, total: i64, digest: &str) -> Result<bool> {
    let mut tx = pool.begin().await?;
    sqlx::query("SET LOCAL synchronous_commit = on")
        .execute(&mut *tx)
        .await?;
    sqlx::query("SET LOCAL lock_timeout = '5s'")
        .execute(&mut *tx)
        .await?;
    let lease = sqlx::query(
        "SELECT 1 FROM public.quota_v2_reservations r
         JOIN public.quota_v2_revocation_requests q
           USING (user_id, epoch, node_id, meter_epoch, reservation_id)
         WHERE r.user_id=$1 AND r.epoch=$2::text::uuid AND r.node_id=$3
           AND r.meter_epoch=$4::text::uuid AND r.reservation_id=$5::text::uuid
           AND q.request_id=$6::text::uuid AND q.applied_revision=$7
           AND q.applied_at IS NOT NULL AND r.node_confirmed IS TRUE
           AND q.observed_used_bytes=$8 FOR UPDATE OF r, q",
    )
    .bind(scope.user_id)
    .bind(&scope.epoch)
    .bind(scope.node_id)
    .bind(&scope.meter_epoch)
    .bind(&scope.reservation_id)
    .bind(&scope.revocation_id)
    .bind(scope.revision)
    .bind(total)
    .fetch_optional(&mut *tx)
    .await?;
    ensure!(lease.is_some(), "unmatched revocation");
    let result = sqlx::query(
        "INSERT INTO public.quota_v2_outcome_anchors
           (user_id, epoch, node_id, meter_epoch, reservation_id, request_id,
            revision, observed_used_bytes, replay_sha256)
         VALUES ($1,$2::text::uuid,$3,$4::text::uuid,$5::text::uuid,$6::text::uuid,$7,$8,$9)
         ON CONFLICT (user_id, epoch, node_id, meter_epoch) DO NOTHING",
    )
    .bind(scope.user_id)
    .bind(&scope.epoch)
    .bind(scope.node_id)
    .bind(&scope.meter_epoch)
    .bind(&scope.reservation_id)
    .bind(&scope.revocation_id)
    .bind(scope.revision)
    .bind(total)
    .bind(digest)
    .execute(&mut *tx)
    .await?;
    let created = result.rows_affected() == 1;
    if !created {
        let previous: Option<String> = sqlx::query_scalar(
            "SELECT replay_sha256 FROM public.quota_v2_outcome_anchors
             WHERE request_id=$1::text::uuid AND reservation_id=$2::text::uuid AND revision=$3
               AND observed_used_bytes=$4",
        )
        .bind(&scope.revocation_id)
        .bind(&scope.reservation_id)
        .bind(scope.revision)
        .bind(total)
        .fetch_optional(&mut *tx)
        .await?;
        ensure!(previous.as_deref() == Some(digest), "conflicting outcome");
    }
    tx.commit().await?;
    Ok(created)
}

#[tokio::test]
#[ignore = "requires two independently signed contenders and an empty disposable ledger"]
async fn postgres_first_delivery() -> Result<()> {
    ensure!(std::env::var("XMESH_AUDIT_DISPOSABLE")? == "1");
    let dsn = std::env::var("QUOTA_TEST_DSN")?;
    ensure!(dsn == "postgresql://quota_test:quota_test_disposable@127.0.0.1:5432/quota_test");
    let root = std::path::PathBuf::from(std::env::var("OUTCOME_FIXTURE")?);
    let read = |name: &str| std::fs::read(root.join(name));
    let (scope, roster): (Scope, Vec<String>) = serde_json::from_slice(&read("scope")?)?;
    let der = read("public.der")?;
    ensure!(der.len() == 44 && der.starts_with(&hex::decode("302a300506032b6570032100")?));
    let key = VerifyingKey::from_bytes(der[12..].try_into()?)?;
    let pool = PgPool::connect(&dsn).await?;
    let a = super::read_pair(&root, 0)?;
    let b = super::read_pair(&root, 1)?;
    let short = &roster[..1];
    assert!(register(&pool, &scope, short, &key, &a).await.is_err());
    let duplicate = super::read_pair(&root, 2)?;
    let err = register(&pool, &scope, &roster, &key, &duplicate)
        .await
        .unwrap_err();
    assert_eq!(err.to_string(), "ambiguous archive");
    let invalid = super::read_pair(&root, 3)?;
    assert!(
        register(&pool, &scope, &roster, &key, &invalid)
            .await
            .is_err()
    );
    let rows: i64 = sqlx::query_scalar("SELECT count(*) FROM public.quota_v2_outcome_anchors")
        .fetch_one(&pool)
        .await?;
    assert_eq!(rows, 0);
    let (left, right) = tokio::join!(
        register(&pool, &scope, &roster, &key, &a),
        register(&pool, &scope, &roster, &key, &b),
    );
    let (winner, conflict) = match (left, right) {
        (Ok(true), Err(err)) => (&a, err),
        (Err(err), Ok(true)) => (&b, err),
        other => anyhow::bail!("unexpected first delivery results: {other:?}"),
    };
    assert_eq!(conflict.to_string(), "conflicting outcome");
    assert!(!register(&pool, &scope, &roster, &key, winner).await?);
    super::check_replay(&pool, &scope, &key, winner).await?;
    pool.close().await;
    Ok(())
}
