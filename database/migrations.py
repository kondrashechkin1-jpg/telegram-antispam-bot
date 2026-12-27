import logging

logger = logging.getLogger(__name__)


async def migrate_schema(conn, dry_run, chat_id):
    # PostgreSQL rolls back all DDL and data changes together on failure.
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout = '5s'")
        await conn.execute("SET LOCAL statement_timeout = '60s'")
        for version, apply in MIGRATIONS:
            await apply(conn)
        if dry_run:
            # Simulation starts fresh after every deployment; production counts are untouched.
            await conn.execute('DELETE FROM moderation_simulation WHERE chat_id=$1', chat_id)
            logger.info('DRY_RUN simulation counters reset for test group')


async def v001_baseline(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS moderation_updates (
            chat_id BIGINT NOT NULL, update_id BIGINT NOT NULL,
            processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (chat_id, update_id)
        )""")
    await conn.execute("""CREATE INDEX IF NOT EXISTS moderation_updates_time_idx
                              ON moderation_updates(processed_at)""")
    await conn.execute('''
            CREATE TABLE IF NOT EXISTS group_members (
                chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
                joined_at TIMESTAMPTZ,
                first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_message_at TIMESTAMPTZ,
                message_count BIGINT NOT NULL DEFAULT 0,
                violations INTEGER NOT NULL DEFAULT 0,
                newcomer_violations INTEGER NOT NULL DEFAULT 0,
                total_violations BIGINT NOT NULL DEFAULT 0,
                last_violation_at TIMESTAMPTZ,
                PRIMARY KEY (chat_id, user_id)
            )
        ''')
    # Lock in whether the FIRST confirmed violation occurred in the first 24h.
    # Existing records from the earlier version are migrated without data loss.
    await conn.execute('''
            ALTER TABLE group_members
            ADD COLUMN IF NOT EXISTS first_violation_newcomer BOOLEAN
        ''')
    # Additive migration: preserve the existing lifetime violation count.
    await conn.execute('''ALTER TABLE group_members
            ADD COLUMN IF NOT EXISTS newcomer_violations INTEGER NOT NULL DEFAULT 0''')
    await conn.execute('''ALTER TABLE group_members
            ADD COLUMN IF NOT EXISTS total_violations BIGINT''')
    await conn.execute('''UPDATE group_members SET total_violations=violations
            WHERE total_violations IS NULL''')
    await conn.execute('''ALTER TABLE group_members
            ALTER COLUMN total_violations SET DEFAULT 0''')
    await conn.execute('''ALTER TABLE group_members
            ALTER COLUMN total_violations SET NOT NULL''')
    await conn.execute('''CREATE TABLE IF NOT EXISTS moderation_history (
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            message_id BIGINT,
            message_text TEXT,
            reason TEXT NOT NULL,
            violation_type TEXT NOT NULL,
            decision_source TEXT NOT NULL,
            action TEXT NOT NULL,
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ,
            ai_confidence DOUBLE PRECISION
        )''')
    # NULL for legacy rows and actions without a ban or mute.
    await conn.execute('''ALTER TABLE moderation_history
            ADD COLUMN IF NOT EXISTS execution_status TEXT''')
    await conn.execute('''CREATE INDEX IF NOT EXISTS moderation_history_occurred_idx
            ON moderation_history (occurred_at)''')
    await conn.execute('''CREATE INDEX IF NOT EXISTS moderation_history_user_idx
            ON moderation_history (chat_id, user_id, occurred_at DESC)''')
    await conn.execute('''
            CREATE TABLE IF NOT EXISTS moderation_simulation (
                chat_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                violations INTEGER NOT NULL DEFAULT 0,
                newcomer_violations INTEGER NOT NULL DEFAULT 0,
                last_violation_at TIMESTAMPTZ,
                first_violation_newcomer BOOLEAN,
                PRIMARY KEY (chat_id, user_id)
            )
        ''')
    await conn.execute('''
            CREATE TABLE IF NOT EXISTS ai_request_budget (
                update_id BIGINT PRIMARY KEY,
                month TEXT NOT NULL,
                day TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        ''')
    await conn.execute('''ALTER TABLE ai_request_budget
            ADD COLUMN IF NOT EXISTS model TEXT,
            ADD COLUMN IF NOT EXISTS reserved_micro BIGINT NOT NULL DEFAULT 5000,
            ADD COLUMN IF NOT EXISTS estimated_micro BIGINT''')
    await conn.execute('''ALTER TABLE moderation_simulation
            ADD COLUMN IF NOT EXISTS newcomer_violations INTEGER NOT NULL DEFAULT 0''')
    await conn.execute('''ALTER TABLE moderation_simulation
            ADD COLUMN IF NOT EXISTS last_violation_at TIMESTAMPTZ''')


JOB_SCHEMA = """CREATE TABLE IF NOT EXISTS moderation_jobs (
    chat_id BIGINT NOT NULL, update_id BIGINT NOT NULL, message_id BIGINT NOT NULL,
    dry BOOLEAN NOT NULL, stage TEXT NOT NULL, payload TEXT NOT NULL,
    token TEXT NOT NULL, attempts INTEGER NOT NULL, created DOUBLE PRECISION NOT NULL,
    due DOUBLE PRECISION NOT NULL, PRIMARY KEY(chat_id, update_id))"""


async def v002_inbox(conn):
    await conn.execute(JOB_SCHEMA)
    await conn.execute("""CREATE INDEX IF NOT EXISTS moderation_due_idx
        ON moderation_jobs(chat_id,dry,due) WHERE stage NOT IN ('done','review')""")
    await conn.execute("""CREATE INDEX IF NOT EXISTS moderation_edit_idx
        ON moderation_jobs(chat_id,message_id,update_id)""")


MIGRATIONS = ((1, v001_baseline), (2, v002_inbox))
