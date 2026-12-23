"""Private, best-effort delivery reports. Never include API responses or credentials."""
import logging


async def alert(bot, settings, message):
    log = logging.getLogger(__name__)
    log.warning("Автопостинг шортсов. %s", message)
    for admin in getattr(settings, "ADMIN_USER_IDS", ()):
        try:
            await bot.send_message(chat_id=admin, text="⚠️ КиноЖдун · Шортсы\n" + message,
                                   parse_mode=None)
        except Exception as exc:
            log.warning("Не удалось уведомить администратора (%s)", type(exc).__name__)
