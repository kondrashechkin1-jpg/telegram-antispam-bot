-- Executed only inside the validated transaction in evaluation/database.py.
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
