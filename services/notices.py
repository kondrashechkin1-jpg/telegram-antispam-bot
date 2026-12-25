import asyncio
import html
import logging

from telegram.constants import ParseMode

from config.constants import NOTICE_TTL_SECONDS

logger = logging.getLogger(__name__)


def user_mention(user):
    safe_name = html.escape(user.full_name or 'Участник')
    return f'<a href="tg://user?id={user.id}">{safe_name}</a>'


def notice_for(action, mention):
    # Newcomer moderation is intentionally silent: delete on first violation,
    # delete + ban on the second, without chat notices.
    if action == 'delete_external_reply_unseen':
        return f'{mention}, удалил твое сообщение, возможно это реклама.'
    if action == 'delete_and_warn_regular_first':
        return f'Поймал за рекламой {mention}. Сообщение удалено, это первое предупреждение.'
    if action == 'delete_and_warn_regular':
        return (f'Поймал за рекламой {mention}. Пока почистил за ним следы, '
                'но в следующий раз засуну кляп в рот на 24 часа. Тебе такое нравится? 🥰')
    if action == 'delete_and_mute':
        return (f'Я медленно вставляю кляп в твой рот на 24 часа, {mention}. '
                'Не рекламируй тут, пожалуйста :(')
    return None


async def delete_notice_later(bot, chat_id, message_id):
    await asyncio.sleep(NOTICE_TTL_SECONDS)
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        logger.exception('Could not remove temporary notice %s', message_id)


async def send_notice(context, chat_id, user, action, decision):
    notice = notice_for(action, user_mention(user))
    if not notice:
        return
    try:
        sent = await context.bot.send_message(chat_id, notice, parse_mode=ParseMode.HTML)
        decision.notice_sent = True
        # Mute notice stays in chat; all other notices disappear after 60 seconds.
        if action != 'delete_and_mute':
            context.application.create_task(delete_notice_later(context.bot, chat_id, sent.message_id))
    except Exception as exc:
        decision.error = type(exc).__name__
        logger.exception('Failed to send moderation notice | action=%s', action)
