//! Read-only replay of a previously authenticated outcome. The initial
//! verifier owns roster and archive validation. A missing anchor is an error.
//! The sibling first-delivery checks below are also disposable tests only.
mod register;
use super::sha256;
use anyhow::{Result, ensure};
use ed25519_dalek::{Signature, VerifyingKey};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgPool;
use std::path::Path;

const BINDING: &[u8] = b"XMESH_QUOTA_V2_NONFINAL_OUTCOME_BINDING_V1\0";
const STOP: &[u8] = b"XMESH_QUOTA_V2_NONFINAL_STOP_CHAIN_V1\0";
const OBSERVATION: &[u8] = b"XMESH_QUOTA_V2_NONFINAL_OBSERVATION_V1\0";

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Scope {
    user_id: i64,
    epoch: String,
    node_id: i64,
    meter_epoch: String,
    reservation_id: String,
    revocation_id: String,
    revision: i64,
}

struct Evidence {
    archive: Vec<u8>,
    binding: Vec<u8>,
    observation: Vec<u8>,
    stop: Vec<u8>,
}

fn authenticated(raw: &[u8], domain: &[u8], key: &VerifyingKey) -> Result<Value> {
    ensure!((1..=8192).contains(&raw.len()), "invalid record length");
    let envelope: Value = serde_json::from_slice(raw)?;
    let mut canonical = serde_json::to_vec(&envelope)?;
    canonical.push(b'\n');
    ensure!(canonical == raw, "noncanonical envelope");
    ensure!(envelope.as_object().is_some_and(|obj| obj.len() == 3));
    ensure!(envelope["algorithm"] == "Ed25519", "wrong algorithm");
    let signature: String = serde_json::from_value(envelope["signature"].clone())?;
    ensure!(super::lower_hex(&signature, 128));
    let signature = Signature::from_slice(&hex::decode(signature)?)?;
    let payload = &envelope["payload"];
    let mut message = domain.to_vec();
    serde_json::to_writer(&mut message, payload)?;
    key.verify_strict(&message, &signature)?;
    ensure!(
        payload["finalMeterVerified"] == false
            && payload["settlementEligible"] == false
            && payload["refundableBytes"] == 0,
        "unexpected authority"
    );
    Ok(payload.clone())
}

fn fingerprint(evidence: &Evidence) -> Result<String> {
    let identity = json!({
        "binding": sha256(&evidence.binding),
        "kind": "xmesh.quota-v2.nonfinal-outcome-replay.v1",
        "stop": sha256(&evidence.stop),
    });
    Ok(sha256(&serde_json::to_vec(&identity)?))
}

fn validate(evidence: &Evidence, key: &VerifyingKey, scope: &Scope) -> Result<i64> {
    ensure!(
        (1..=65_536).contains(&evidence.archive.len()),
        "archive size"
    );
    let binding = authenticated(&evidence.binding, BINDING, key)?;
    let observation = authenticated(&evidence.observation, OBSERVATION, key)?;
    let stop = authenticated(&evidence.stop, STOP, key)?;
    let cp = &observation["checkpoint"];
    let digest = sha256(&evidence.observation);
    ensure!(
        binding["archiveSha256"] == sha256(&evidence.archive)
            && binding["observationSha256"] == digest
            && stop["observationSha256"] == digest
            && binding["checkpointSha256"] == observation["checkpointSha256"]
            && stop["checkpointSha256"] == observation["checkpointSha256"]
            && stop["oldRuntimeId"] == cp["runtimeId"],
        "outcome chain mismatch"
    );
    ensure!(
        binding["nodeId"] == scope.node_id && observation["nodeId"] == scope.node_id,
        "wrong node"
    );
    for record in [cp, &stop] {
        ensure!(
            record["nodeId"] == scope.node_id
                && record["userId"] == scope.user_id
                && record["epoch"] == scope.epoch
                && record["meterEpoch"] == scope.meter_epoch
                && record["reservationId"] == scope.reservation_id
                && record["revocationId"] == scope.revocation_id
                && record["revision"] == scope.revision,
            "wrong lease"
        );
    }
    let up: u64 = serde_json::from_value(cp["uplinkBytes"].clone())?;
    let down: u64 = serde_json::from_value(cp["downlinkBytes"].clone())?;
    Ok(i64::try_from(u128::from(up) + u128::from(down))?)
}

// The scope and key are supplied by the trusted caller. Exact equality with
// the stored digest transitively pins the observation and original Go bytes.
async fn check_replay(
    pool: &PgPool,
    scope: &Scope,
    key: &VerifyingKey,
    evidence: &Evidence,
) -> Result<()> {
    let total = validate(evidence, key, scope)?;
    let expected = fingerprint(evidence)?;
    let stored: Option<String> = sqlx::query_scalar(
        "SELECT a.replay_sha256 FROM public.quota_v2_outcome_anchors a
         JOIN public.quota_v2_revocation_requests q
           USING (user_id, epoch, node_id, meter_epoch, reservation_id, request_id)
         JOIN public.quota_v2_reservations r
           USING (user_id, epoch, node_id, meter_epoch, reservation_id)
         WHERE a.user_id=$1 AND a.epoch=$2::text::uuid AND a.node_id=$3
           AND a.meter_epoch=$4::text::uuid AND a.reservation_id=$5::text::uuid
           AND a.request_id=$6::text::uuid AND a.revision=$7
           AND q.applied_revision=a.revision AND q.applied_at IS NOT NULL
           AND q.observed_used_bytes=$8 AND a.observed_used_bytes=$8
           AND r.node_confirmed IS TRUE",
    )
    .bind(scope.user_id)
    .bind(&scope.epoch)
    .bind(scope.node_id)
    .bind(&scope.meter_epoch)
    .bind(&scope.reservation_id)
    .bind(&scope.revocation_id)
    .bind(scope.revision)
    .bind(total)
    .fetch_optional(pool)
    .await?;
    ensure!(
        stored.as_ref() == Some(&expected),
        "missing or changed anchor"
    );
    Ok(())
}

fn read_pair(root: &Path, index: usize) -> Result<Evidence> {
    Ok(Evidence {
        archive: std::fs::read(root.join(format!("archive{index}")))?,
        binding: std::fs::read(root.join(format!("binding{index}")))?,
        observation: std::fs::read(root.join("observation"))?,
        stop: std::fs::read(root.join("stop"))?,
    })
}

#[tokio::test]
#[ignore = "requires disposable outcome ledger and independently signed Node records"]
async fn postgres_replay() -> Result<()> {
    ensure!(std::env::var("XMESH_AUDIT_DISPOSABLE")? == "1");
    let dsn = std::env::var("QUOTA_TEST_DSN")?;
    ensure!(dsn == "postgresql://quota_test:quota_test_disposable@127.0.0.1:5432/quota_test");
    let root = std::path::PathBuf::from(std::env::var("OUTCOME_FIXTURE")?);
    let read = |name: &str| std::fs::read(root.join(name));
    let (scope, _): (Scope, Vec<String>) = serde_json::from_slice(&read("scope")?)?;
    let (winner, _): (usize, Value) = serde_json::from_slice(&read("reference")?)?;
    ensure!(winner < 2);
    let der = read("public.der")?;
    ensure!(der.len() == 44 && der.starts_with(&hex::decode("302a300506032b6570032100")?));
    let key = VerifyingKey::from_bytes(der[12..].try_into()?)?;
    let pool = PgPool::connect(&dsn).await?;
    let mut original = read_pair(&root, winner)?;
    let alternate = read_pair(&root, 1 - winner)?;
    check_replay(&pool, &scope, &key, &original).await?;
    // The competing version is itself signed, with the same byte totals.
    assert_eq!(
        validate(&original, &key, &scope)?,
        validate(&alternate, &key, &scope)?
    );
    let conflict = check_replay(&pool, &scope, &key, &alternate)
        .await
        .unwrap_err();
    assert_eq!(conflict.to_string(), "missing or changed anchor");
    original.archive.push(b' ');
    assert!(validate(&original, &key, &scope).is_err());
    original.archive.pop();
    let wrong_key = ed25519_dalek::SigningKey::from_bytes(&[7; 32]).verifying_key();
    assert!(validate(&original, &wrong_key, &scope).is_err());
    check_replay(&pool, &scope, &key, &original).await?;
    pool.close().await;
    Ok(())
}
