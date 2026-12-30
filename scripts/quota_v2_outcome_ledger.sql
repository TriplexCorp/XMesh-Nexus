-- Disposable Nexus audit only. No production migration or settlement path.
CREATE TABLE public.quota_v2_outcome_anchors (
    user_id bigint NOT NULL,
    epoch uuid NOT NULL,
    node_id bigint NOT NULL,
    meter_epoch uuid NOT NULL,
    reservation_id uuid NOT NULL,
    request_id uuid NOT NULL UNIQUE REFERENCES public.quota_v2_revocation_requests(request_id),
    revision bigint NOT NULL CHECK (revision > 0),
    observed_used_bytes bigint NOT NULL CHECK (observed_used_bytes >= 0),
    replay_sha256 text NOT NULL CHECK (replay_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (user_id, epoch, node_id, meter_epoch),
    FOREIGN KEY (user_id, epoch, node_id, meter_epoch)
        REFERENCES public.quota_v2_reservations(user_id, epoch, node_id, meter_epoch)
);

REVOKE ALL ON public.quota_v2_outcome_anchors FROM PUBLIC;

-- The request and reservation can both exist but belong to different leases.
-- Check the complete join at insertion, including the signed raw total. This
-- is a relational guard only. Signature verification stays with the caller.
CREATE FUNCTION public.quota_v2_check_outcome_lease() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM public.quota_v2_reservations r
    JOIN public.quota_v2_revocation_requests q
      USING (user_id, epoch, node_id, meter_epoch, reservation_id)
    WHERE r.user_id = NEW.user_id AND r.epoch = NEW.epoch
      AND r.node_id = NEW.node_id AND r.meter_epoch = NEW.meter_epoch
      AND r.reservation_id = NEW.reservation_id AND r.node_confirmed IS TRUE
      AND q.request_id = NEW.request_id AND q.applied_revision = NEW.revision
      AND q.applied_at IS NOT NULL AND q.observed_used_bytes = NEW.observed_used_bytes
    FOR UPDATE OF r, q;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'outcome does not match applied revocation' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER quota_v2_require_outcome_lease
BEFORE INSERT ON public.quota_v2_outcome_anchors
FOR EACH ROW EXECUTE FUNCTION public.quota_v2_check_outcome_lease();

CREATE FUNCTION public.quota_v2_keep_outcome_anchor() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'immutable nonfinal outcome anchor' USING ERRCODE = '42501';
END;
$$;

CREATE TRIGGER quota_v2_preserve_outcome
BEFORE UPDATE OR DELETE OR TRUNCATE ON public.quota_v2_outcome_anchors
FOR EACH STATEMENT EXECUTE FUNCTION public.quota_v2_keep_outcome_anchor();
