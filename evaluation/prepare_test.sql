-- Run manually in the TEST bot database only. Requires its existing budget table.
BEGIN;
SELECT update_id, day, month, reserved_micro, estimated_micro, model
FROM public.ai_request_budget LIMIT 0;

CREATE TABLE IF NOT EXISTS public.luna_stage2_guard (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    environment_id text NOT NULL,
    db_name text NOT NULL,
    run_spec jsonb
);
CREATE TABLE IF NOT EXISTS public.luna_stage2_results (
    update_id bigint PRIMARY KEY REFERENCES public.ai_request_budget(update_id)
        CHECK (update_id BETWEEN -100 AND -1),
    result jsonb NOT NULL,
    saved_at timestamptz NOT NULL DEFAULT now()
);
-- Replace the placeholder with the Railway test environment ID before running.
INSERT INTO public.luna_stage2_guard (environment_id, db_name)
VALUES ('REPLACE_TEST_ENVIRONMENT_ID', current_database())
ON CONFLICT (singleton) DO NOTHING;
COMMIT;
