-- Disposable Nexus audit only. No production migration or settlement path.
CREATE TABLE public.quota_v2_outcome_anchors (
    user_id bigint NOT NULL,
    epoch uuid NOT NULL,
    node_id bigint NOT NULL,
    meter_epoch uuid NOT NULL,
    reservation_id uuid NOT NULL,
    request_id uuid NOT NULL UNIQUE REFERENCES public.quota_v2_revocation_requests(request_id),
    revision bigint NOT NULL CHECK (revision > 0),
    replay_sha256 text NOT NULL CHECK (replay_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (user_id, epoch, node_id, meter_epoch),
    FOREIGN KEY (user_id, epoch, node_id, meter_epoch)
        REFERENCES public.quota_v2_reservations(user_id, epoch, node_id, meter_epoch)
);

REVOKE ALL ON public.quota_v2_outcome_anchors FROM PUBLIC;

CREATE FUNCTION public.quota_v2_keep_outcome_anchor() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'immutable nonfinal outcome anchor' USING ERRCODE = '42501';
END;
$$;

CREATE TRIGGER quota_v2_preserve_outcome
BEFORE UPDATE OR DELETE OR TRUNCATE ON public.quota_v2_outcome_anchors
FOR EACH STATEMENT EXECUTE FUNCTION public.quota_v2_keep_outcome_anchor();
