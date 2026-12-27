"""Persist eligible messages before PTB advances its polling offset."""
import asyncio
from functools import partial
from types import SimpleNamespace as NS

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import filters

from database import jobs
from moderation.context import build_message_context
from services.owner import incident

ROUTE = filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND


async def persist(cfg, pool, update):
    msg, user = update.effective_message, update.effective_user
    body = msg.text or msg.caption or ''
    ctx = build_message_context(msg, body)
    urls = [e.url for e in (*(msg.entities or ()), *(msg.caption_entities or ()))
            if e.type == 'text_link' and e.url]
    data = dict(message=msg.message_id, user=user.id, body=body, urls=urls, context=ctx)
    await jobs.enqueue(pool, cfg.ALLOWED_CHAT_ID, update.update_id, msg.message_id, cfg.DRY_RUN, data)


def restore(job, bot):
    data = job.data
    ctx = data["context"]
    msg = NS(text=data["body"], caption=None, message_id=data["message"],
             entities=[NS(type="text_link", url=url) for url in data["urls"]],
             caption_entities=[], saved_context=ctx,
             delete=partial(bot.delete_message, job.chat, data["message"]))
    return NS(update_id=job.uid, effective_chat=NS(id=job.chat), effective_message=msg,
              effective_user=NS(id=data["user"], full_name="Участник", is_bot=False))


class Inbox(asyncio.Queue):
    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.app = None

    async def put(self, item):
        if (isinstance(item, Update) and item.effective_chat
                and item.effective_chat.id == self.cfg.ALLOWED_CHAT_ID
                and item.effective_user and not item.effective_user.is_bot
                and ROUTE.check_update(item)):
            try:
                await persist(self.cfg, self.app.bot_data["db"], item)
            except Exception:
                await incident(self.app, "storage")
                # PTB 22.5 advances offset only after the entire batch was queued.
                raise TelegramError("Inbox unavailable") from None
        await super().put(item)
