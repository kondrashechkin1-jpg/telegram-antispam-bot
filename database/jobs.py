"""Durable inbox. Every state transition is fenced by the current lease token."""
import asyncio
import asyncpg
import json
import time
import uuid
from dataclasses import dataclass

LEASE = 120
TERMINAL = ("done", "review")


async def enqueue(pool, chat, uid, message, dry, payload):
    async with pool.acquire() as conn:
        await conn.execute("""INSERT INTO moderation_jobs
            (chat_id, update_id, message_id, dry, payload, created, due, stage, token, attempts)
            VALUES ($1,$2,$3,$4,$5,$6,0,'queued','',0)
            ON CONFLICT (chat_id,update_id) DO NOTHING""",
            chat, uid, message, dry, json.dumps(payload), time.time())


def review_evidence(data, previous_stage):
    """Identifiers and action state, without message text, links or AI reasons."""
    evidence = {"previous_stage": previous_stage}
    for field in ("user", "message", "history_id"):
        value = data.get(field)
        if type(value) is int and 0 < value < 2**63:
            evidence[field] = value
    decision = data.get("decision")
    if isinstance(decision, dict):
        for field in ("planned", "source", "executed", "error"):
            value = decision.get(field)
            if isinstance(value, str):
                # Action names, source and exception classes only; never a
                # free-form reason or raw Telegram/OpenAI response.
                if value.isascii() and value.replace("_", "").isalnum() and len(value) <= 64:
                    evidence[field] = value
    return evidence


@dataclass
class Job:
    pool: object
    chat: int
    uid: int
    token: str
    stage: str
    data: dict
    attempts: int
    created: float

    async def save(self, stage, conn=None, *, delay=None):
        if conn is None:
            # Retry only this fenced checkpoint. Never repeat an external call.
            for attempt in range(3):
                try:
                    async with self.pool.acquire() as connection:
                        return await self.save(stage, connection, delay=delay)
                except (ConnectionError, TimeoutError, asyncpg.PostgresConnectionError):
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.25 * 2**attempt)
        release = delay is not None or stage in TERMINAL
        # Retain only minimal evidence for an unresolved action. Keeping the full
        # message would expose unnecessary chat contents in an incident archive;
        # dropping everything would make manual review impossible.
        payload = (review_evidence(self.data, self.stage) if stage == "review"
                   else {} if stage == "done" else self.data)
        updated = await conn.fetchval("""UPDATE moderation_jobs SET stage=$4,payload=$5,
            due=$6,token=$7 WHERE chat_id=$1 AND update_id=$2 AND token=$3
            RETURNING update_id""", self.chat, self.uid, self.token, stage, json.dumps(payload),
            time.time() + (LEASE if delay is None else delay), '' if release else self.token)
        if updated is None:
            raise RuntimeError("Lease lost")
        self.stage = stage


async def acquire(pool, chat, uid, dry):
    token = uuid.uuid4().hex
    now = time.time()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""UPDATE moderation_jobs SET token=$3,due=$4,attempts=attempts+1
            WHERE chat_id=$1 AND update_id=$2 AND dry=$5 AND due <= $6
            AND stage NOT IN ('done','review') RETURNING stage,payload,attempts,created""",
            chat, uid, token, now + LEASE, dry, now)
    if row:
        return Job(pool, chat, uid, token, row['stage'], json.loads(row['payload']),
                   row['attempts'], row['created'])


async def due(pool, chat, dry):
    async with pool.acquire() as conn:
        return await conn.fetch("""SELECT update_id FROM moderation_jobs
            WHERE chat_id=$1 AND dry=$2 AND stage NOT IN ('done','review')
            AND due <= $3 AND created <= $4 ORDER BY created LIMIT 25""",
            chat, dry, time.time(), time.time() - 15)


async def superseded(job):
    async with job.pool.acquire() as conn:
        return await conn.fetchval("""SELECT 1 FROM moderation_jobs
            WHERE chat_id=$1 AND message_id=$2 AND update_id>$3 LIMIT 1""",
            job.chat, job.data['message'], job.uid)
