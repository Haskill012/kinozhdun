"""Фоновые периодические задачи планировщика APScheduler."""

import asyncio
import logging
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo
from aiogram import Bot
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from bot.config import Settings
from bot.db.repositories import Repository
from bot.services.channel import ChannelPublisher
from bot.services.shorts_alerts import alert
from bot.services.tmdb import TMDBClient
from bot.services.tracker import TrackerService
from bot.services.social_editorial import catalog_candidates, resolve_catalog_item
from bot.services.episode_reminders import episodes_on_date
from bot.keyboards.inline import notification_item_keyboard
from bot.utils.formatting import (
    format_announced_notification,
    format_released_notification,
    format_reminder_notification,
    format_status_change_notification,
    format_episode_tomorrow_notification,
)

logger = logging.getLogger(__name__)


def episode_reminder_now():
    return datetime.now(ZoneInfo("Europe/Moscow"))


async def check_episode_reminders_job(bot: Bot, session_factory, tmdb_client: TMDBClient,
                                     settings: Settings) -> None:
    """Notify subscribers once per episode on the preceding Moscow calendar day."""
    now = episode_reminder_now()
    if not 10 <= now.hour < 22:
        return
    target = now.date() + timedelta(days=1)
    try:
        async with session_factory() as session:
            repo = Repository(session)
            items = await repo.get_tracked_series()
            cache = {}
            for item in items:
                if not item.user or not item.user.telegram_id:
                    continue
                try:
                    if item.tmdb_id not in cache:
                        details = await tmdb_client.get_tv_details(item.tmdb_id)
                        cache[item.tmdb_id] = (await episodes_on_date(tmdb_client, item.tmdb_id, details, target)
                                              if details else [])
                    unnotified_episodes = []
                    for episode in cache[item.tmdb_id]:
                        event = f"episode_tomorrow:{episode['season_number']}:{episode['episode_number']}:{target.isoformat()}"
                        if not await repo.has_notification(item.id, event):
                            unnotified_episodes.append(episode)
                    if not unnotified_episodes:
                        continue
                    text = format_episode_tomorrow_notification(item, unnotified_episodes)
                    kb = notification_item_keyboard(item_id=item.id, media_type="tv",
                                                   tmdb_id=item.tmdb_id, tmdb_url=item.tmdb_url,
                                                   bot_username=settings.BOT_USERNAME)
                    await bot.send_message(item.user.telegram_id, text, reply_markup=kb,
                                           parse_mode=ParseMode.HTML)
                    for episode in unnotified_episodes:
                        event = f"episode_tomorrow:{episode['season_number']}:{episode['episode_number']}:{target.isoformat()}"
                        await repo.log_notification(item.id, event, text)
                    # Persist each successful send before moving to another subscriber.
                    await session.commit()
                except Exception:
                    logger.warning("Не удалось обработать напоминание о серии; повтор при следующей проверке.")
    except Exception:
        logger.exception("Ошибка проверки напоминаний о новых сериях.")


async def check_updates_job(
    bot: Bot, session_factory, tmdb_client: TMDBClient, settings: Settings
) -> None:
    """Периодическая проверка появления дат выхода новых сезонов и релизов."""
    logger.info("Запуск фоновой проверки обновлений по каталогу TMDB...")
    try:
        tracker = TrackerService(session_factory, tmdb_client)
        updates = await tracker.check_all_updates()

        if not updates:
            logger.info("Проверка завершена. Новых анонсов и релизов не обнаружено.")
            return

        logger.info(f"Обнаружено {len(updates)} обновлений, отправляю уведомления...")

        async with session_factory() as session:
            repo = Repository(session)
            for update in updates:
                telegram_id = update.get("telegram_id")
                item = update.get("item")
                update_type = update.get("type")
                info = update.get("info", {})

                if not telegram_id or not item:
                    continue

                if update_type == "announced":
                    text = format_announced_notification(item, info)
                elif update_type == "released":
                    text = format_released_notification(item)
                elif update_type == "status_change":
                    text = format_status_change_notification(item, info)
                else:
                    continue

                kb = notification_item_keyboard(
                    item_id=item.id,
                    media_type=item.media_type,
                    tmdb_id=item.tmdb_id,
                    tmdb_url=getattr(item, "tmdb_url", None),
                    bot_username=settings.BOT_USERNAME,
                )

                try:
                    await bot.send_message(telegram_id, text, reply_markup=kb, parse_mode=ParseMode.HTML)
                    await repo.mark_notified(item.id, update_type)
                    await repo.log_notification(item.id, update_type, text)
                except Exception as send_err:
                    logger.warning(f"Не удалось отправить уведомление пользователю {telegram_id}: {send_err}")

            await session.commit()

        logger.info("Все уведомления успешно обработаны.")

    except Exception as e:
        logger.error(f"Ошибка при выполнении задачи check_updates_job: {e}", exc_info=True)


async def check_reminders_job(bot: Bot, session_factory) -> None:
    """Периодическая проверка приближающихся премьер (за 3 дня)."""
    logger.info("Запуск проверки приближающихся премьер (напоминания)...")
    try:
        async with session_factory() as session:
            repo = Repository(session)
            items_to_remind = await repo.get_items_for_reminder(days_before=3)

            if not items_to_remind:
                logger.info("Нет премьер, требующих напоминания за 3 дня.")
                return

            for item in items_to_remind:
                if item.user and item.user.telegram_id:
                    text = format_reminder_notification(item, days_left=3)
                    bot_username = getattr(bot, "settings", None).BOT_USERNAME if hasattr(bot, "settings") and bot.settings else "kinojdun_bot"
                    kb = notification_item_keyboard(
                        item_id=item.id,
                        media_type=item.media_type,
                        tmdb_id=item.tmdb_id,
                        tmdb_url=getattr(item, "tmdb_url", None),
                        bot_username=bot_username,
                    )
                    try:
                        await bot.send_message(item.user.telegram_id, text, reply_markup=kb, parse_mode=ParseMode.HTML)
                        await repo.mark_notified(item.id, "reminder")
                        await repo.log_notification(item.id, "reminder", text)
                    except Exception as send_err:
                        logger.warning(
                            f"Не удалось отправить напоминание {item.user.telegram_id}: {send_err}"
                        )

            await session.commit()

        logger.info("Обработка напоминаний завершена.")

    except Exception as e:
        logger.error(f"Ошибка при выполнении задачи check_reminders_job: {e}", exc_info=True)


async def check_channel_queue_job(bot: Bot, session_factory, settings: Settings) -> None:
    """Периодическая проверка и публикация отложенных постов из очереди в Telegram-канал."""
    if not settings.TELEGRAM_CHANNEL_ID or not settings.CHANNEL_POSTING_ENABLED:
        return

    try:
        publisher = ChannelPublisher(session_factory, settings, bot)
        published_count = await publisher.publish_pending_queue()
        if published_count > 0:
            logger.info(f"Опубликовано {published_count} отложенных постов в Telegram-канал.")
    except Exception as e:
        logger.error(f"Ошибка при публикации очереди в канал: {e}", exc_info=True)


async def daily_digest_job(
    bot: Bot, session_factory, settings: Settings, tmdb_client: Optional[TMDBClient] = None
) -> None:
    """Ежедневный выпуск дайджеста «Что выходит сегодня»."""
    if not settings.DAILY_DIGEST_ENABLED:
        return
    if settings.DAILY_DIGEST_SKIP_WEEKLY_DAY and settings.WEEKLY_DIGEST_ENABLED and episode_reminder_now().weekday() == settings.WEEKLY_DIGEST_DAY:
        return
    logger.info("Запуск формирования утреннего дайджеста «Что выходит сегодня»...")
    try:
        publisher = ChannelPublisher(session_factory, settings, bot, tmdb_client=tmdb_client)
        post = await publisher.create_daily_digest()
        if post:
            logger.info(f"Утренний дайджест успешно сформирован (ID: {post.id}, статус: {post.status}).")
    except Exception as e:
        logger.error(f"Ошибка при формировании утреннего дайджеста: {e}", exc_info=True)



async def weekly_digest_job(
    bot: Bot, session_factory, settings: Settings, tmdb_client: Optional[TMDBClient] = None
) -> None:
    """Еженедельный выпуск дайджеста «Главные премьеры недели»."""
    if not settings.WEEKLY_DIGEST_ENABLED:
        return
    logger.info("Запуск формирования еженедельного дайджеста «Главные премьеры недели»...")
    try:
        publisher = ChannelPublisher(session_factory, settings, bot, tmdb_client=tmdb_client)
        post = await publisher.create_weekly_digest()
        if post:
            logger.info(f"Еженедельный дайджест успешно сформирован (ID: {post.id}, статус: {post.status}).")
    except Exception as e:
        logger.error(f"Ошибка при формировании еженедельного дайджеста: {e}", exc_info=True)


async def daily_shorts_job(
    bot: Bot, session_factory, settings: Settings, tmdb_client: Optional[TMDBClient] = None,
    edition=None,
) -> None:
    """Ежедневное создание и дистрибуция вертикального шортса (Shorts/Reels/Clips) о главной премьере."""
    if not getattr(settings, "SHORTS_ENABLED", True) or not getattr(settings, "SHORTS_AUTO_PUBLISH", True):
        return
    if not (getattr(settings, "CHANNEL_POSTING_ENABLED", True)
            and getattr(settings, "CHANNEL_AUTO_PUBLISH", True)):
        return
    label = {"news": "Продолжение", "story": "Кино на вечер"}.get(edition, "Премьера")
    slot = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M МСК")
    post = None
    publisher = None
    from bot.services.shorts_writer import enabled
    reason = "нет готового ролика после отбора и проверки качества"
    logger.info("Запуск шортса %s, %s", label, slot)
    try:
        publisher = ChannelPublisher(session_factory, settings, bot, tmdb_client=tmdb_client)
        publisher.short_reason = None
        from bot.services import shorts_stock as stock
        has_stock = any(stock.ROOT.glob("*/*/magazine.json"))
        if not enabled() and not has_stock:
            reason = "DeepSeek или режиссёр недоступен"
            return
        from bot.services.shorts_slot import publish_reserved_slot
        reserved, post = await publish_reserved_slot(publisher)
        if reserved:
            reason = "не удалось выпустить зарезервированный ролик"
            logger.info("Результат зарезервированного слота: %s", getattr(post, "status", None))
            return
        if edition:
            from bot.services.evening_delivery import publish_evening_short
            post = await publish_evening_short(publisher, edition=edition)
            logger.info("Выпуск %s: %s", edition, getattr(post, "status", "не подготовлен"))
            return
        from bot.services.shorts_slot import deliver_premiere
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        prepared = None
        if has_stock:
            seen, recent = await stock.history(session_factory)
            prepared = await asyncio.to_thread(stock.take, "premiere", seen, recent, today)
        if prepared:
            folder, data = prepared
            item = data["item"]
            _, post = await deliver_premiere(publisher, folder, dict(
                title=item["title"], tmdb_id=item["id"], media_type=item["media_type"],
                release_date=item["release"], overview=item["overview"], poster_path=item.get("poster_path")))
        elif enabled():
            post = await publisher.create_daily_premiere_short()
        # Never replace a post after any delivery attempt (including uncertain transport failures).
        if post is None or post.status == "generation_failed":
            if post is not None:
                logger.warning(
                    "Премьерный шортс #%s не опубликован (статус: %s), запускаю резервный сценарий.",
                    post.id, post.status,
                )
            from bot.services.evening_delivery import publish_evening_short
            post = await publish_evening_short(publisher, edition="morning")
        if post and post.status == "published":
            logger.info(f"Ежедневный шортс успешно сформирован и опубликован (ID: {post.id}, тайтл: «{post.title}»).")
        elif post:
            logger.warning("Шортс #%s завершён со статусом %s, повторная отправка запрещена.", post.id, post.status)
        else:
            logger.info("Кандидатов для ежедневного шортса не найдено или шортс на сегодня уже опубликован.")
    except Exception as e:
        reason = f"ошибка обработки ({type(e).__name__})"
        logger.error(f"Ошибка при создании ежедневного шортса: {e}", exc_info=True)
    finally:
        if getattr(post, "status", None) != "published":
            from bot.services.shorts_writer import budget
            used, cap, *_ = budget()
            if getattr(publisher, "short_reason", None):
                reason = publisher.short_reason
            if used >= cap:
                reason = f"исчерпан лимит сценариев {used}/{cap}, подходящий запас закончился"
            elif not enabled():
                reason = "DeepSeek или режиссёр недоступен, подходящий запас закончился"
            if post is not None:
                reason = f"пост №{post.id}, статус {post.status}"
            await alert(bot, settings, f"{slot} · {label}. Публикация не подтверждена — {reason}. "
                        f"Сценарии за месяц — {used}/{cap}.")


async def trailer_subtitles_job(bot: Bot, session_factory, settings: Settings) -> None:
    """Подготовка новых трейлеров с субтитрами и постановка постов в очередь модерации."""
    from bot.services.trailer_publish import enabled, prepare_trailer_posts

    if not enabled():
        return
    try:
        created = await prepare_trailer_posts(session_factory, settings, bot)
        logger.info("Trailer subtitles: queued posts %s", created)
    except Exception as e:  # noqa: BLE001 — джоб не должен ронять планировщик
        logger.error(f"Ошибка подготовки трейлеров с субтитрами: {e}", exc_info=True)


async def check_vk_feed_job(session_factory, settings: Settings, tmdb_client=None) -> None:
    """Периодическая публикация очередной новинки из каталога в сообщество ВКонтакте."""
    if not getattr(settings, "VK_POSTING_ENABLED", False):
        return
    if not settings.VK_AUTO_PUBLISH:
        return
    if not settings.VK_ACCESS_TOKEN or not settings.VK_GROUP_ID:
        return

    publisher = None
    try:
        import json
        from datetime import date
        from zoneinfo import ZoneInfo
        from bot.services.vk_publisher import VKPublisher
        from bot.services.channel import generate_event_fingerprint

        publisher = VKPublisher(session_factory, settings)
        if not publisher.is_configured():
            return

        seed_file = Path(__file__).parent.parent.parent / "website" / "catalog_seed.json"
        if not seed_file.exists():
            return

        with open(seed_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        titles = data.get("titles", [])
        if not titles:
            return

        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        async with session_factory() as session:
            repo = Repository(session)
            candidates_list = list(catalog_candidates(titles, today))

            # Если в сид-каталоге закончились свежие премьеры, дополняем из TMDB Discover
            if tmdb_client:
                try:
                    fresh_m = await tmdb_client.discover_upcoming_movies(today, today + timedelta(days=45))
                    for m in fresh_m:
                        if m.get("id") and not any(c.get("id") == m["id"] for c in candidates_list):
                            candidates_list.append({
                                "id": m["id"],
                                "media_type": "movie",
                                "title": m.get("title"),
                                "overview": m.get("overview"),
                                "release_date": m.get("release_date"),
                                "poster": m.get("poster_path"),
                                "popularity": m.get("popularity", 0),
                                "rating": m.get("vote_average", 0),
                            })
                except Exception as tmdb_err:
                    logger.warning("Ошибка получения TMDB discover для VK feed: %s", tmdb_err)

            for item in candidates_list:
                item = await resolve_catalog_item(item, tmdb_client, today, settings)
                if item is None:
                    continue
                release_d = item["air_date"]
                # СТРОГО: прошедшие премьеры (старше 7 дней) не публикуются в ленту!
                if release_d and (release_d - today).days < -7:
                    continue
                date_str = release_d.isoformat() if release_d else "nodate"
                event_type = item["event_type"]

                h = generate_event_fingerprint(
                    tmdb_id=item.get("id"),
                    media_type=item.get("media_type", "movie"),
                    event_type=event_type,
                    season_number=item.get("season"),
                    extra_key=date_str,
                )
                if not await repo.is_vk_post_exists(h):
                    post_id = await publisher.publish_event(
                        title=item["title"],
                        media_type=item.get("media_type", "movie"),
                        event_type=event_type,
                        season_number=item.get("season"),
                        tmdb_id=item.get("id"),
                        air_date=release_d,
                        episode_number=item.get("episode_number"),
                        genres=item.get("genres", []),
                        overview=item.get("overview"),
                        network=item.get("network"),
                        poster_path=(item.get("image") or item.get("poster")) if settings.VK_ATTACHMENT_MODE == "community_photo" else (item.get("poster") or item.get("image")),
                        item_id=item.get("id"),
                    )
                    if post_id:
                        logger.info(f"Фоновая автопубликация в VK: «{item['title']}» (post_id={post_id})")
                    break
    except Exception as e:
        logger.error(f"Ошибка при фоновой публикации в VK: {e}", exc_info=True)
    finally:
        if publisher:
            await publisher.close()


async def check_dzen_feed_job(session_factory, settings: Settings, bot: Optional[Bot] = None, tmdb_client=None) -> None:
    """Периодическая публикация актуальной премьеры или отправка очереди в канал Дзена."""
    if not getattr(settings, "DZEN_POSTING_ENABLED", False):
        return
    if not getattr(settings, "DZEN_AUTO_PUBLISH", True):
        return
    if settings.DZEN_SYNC_MODE == "telegram_sync":
        return

    publisher = None
    try:
        import json
        from datetime import date
        from zoneinfo import ZoneInfo
        from bot.services.dzen_publisher import DzenPublisher
        from bot.services.channel import generate_event_fingerprint

        publisher = DzenPublisher(session_factory, settings, bot=bot)
        if not publisher.is_configured():
            return

        # Сначала проверяем отложенную очередь
        sent = await publisher.publish_pending_queue()
        if sent > 0:
            return

        seed_file = Path(__file__).parent.parent.parent / "website" / "catalog_seed.json"
        if not seed_file.exists():
            return

        with open(seed_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        titles = data.get("titles", [])
        if not titles:
            return

        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        async with session_factory() as session:
            repo = Repository(session)
            candidates_list = list(catalog_candidates(titles, today))

            if tmdb_client:
                try:
                    fresh_m = await tmdb_client.discover_upcoming_movies(today, today + timedelta(days=45))
                    for m in fresh_m:
                        if m.get("id") and not any(c.get("id") == m["id"] for c in candidates_list):
                            candidates_list.append({
                                "id": m["id"],
                                "media_type": "movie",
                                "title": m.get("title"),
                                "overview": m.get("overview"),
                                "release_date": m.get("release_date"),
                                "poster": m.get("poster_path"),
                                "popularity": m.get("popularity", 0),
                                "rating": m.get("vote_average", 0),
                            })
                except Exception as tmdb_err:
                    logger.warning("Ошибка получения TMDB discover для Dzen feed: %s", tmdb_err)

            for item in candidates_list:
                item = await resolve_catalog_item(item, tmdb_client, today, settings)
                if item is None:
                    continue
                release_d = item["air_date"]
                # СТРОГО: прошедшие премьеры (старше 7 дней) не публикуются в ленту!
                if release_d and (release_d - today).days < -7:
                    continue
                date_str = release_d.isoformat() if release_d else "nodate"
                event_type = item["event_type"]

                h = generate_event_fingerprint(
                    tmdb_id=item.get("id"),
                    media_type=item.get("media_type", "movie"),
                    event_type=event_type,
                    season_number=item.get("season"),
                    extra_key=date_str,
                )
                if not await repo.is_dzen_post_exists(h):
                    post = await publisher.publish_event(
                        title=item["title"],
                        media_type=item.get("media_type", "movie"),
                        event_type=event_type,
                        season_number=item.get("season"),
                        tmdb_id=item.get("id"),
                        air_date=release_d,
                        episode_number=item.get("episode_number"),
                        genres=item.get("genres", []),
                        overview=item.get("overview"),
                        network=item.get("network"),
                        poster_path=item.get("poster") or item.get("image"),
                    )
                    if post:
                        logger.info(f"Фоновая автопубликация в Дзен: «{item['title']}» (status={post.status})")
                    break
    except Exception as e:
        logger.error(f"Ошибка при фоновой публикации в Дзен: {e}", exc_info=True)
    finally:
        if publisher:
            await publisher.close()


def setup_scheduler(
    bot: Bot, session_factory, tmdb_client: TMDBClient, settings: Settings
) -> AsyncIOScheduler:
    """Настройка и конфигурирование планировщика задач."""
    scheduler = AsyncIOScheduler(timezone="Europe/Moscow")
    now_utc = datetime.now(timezone.utc)

    if settings.VK_POSTING_ENABLED and settings.VK_AUTO_PUBLISH:
        scheduler.add_job(
            check_vk_feed_job, "cron", day_of_week=settings.VK_POST_DAYS,
            hour=settings.VK_POST_HOUR, minute=settings.VK_POST_MINUTE,
            kwargs={"session_factory": session_factory, "settings": settings, "tmdb_client": tmdb_client},
            coalesce=True, max_instances=1, misfire_grace_time=900,
            id="check_vk_feed", replace_existing=True,
        )

    if getattr(settings, "DZEN_POSTING_ENABLED", False) and settings.DZEN_AUTO_PUBLISH and settings.DZEN_SYNC_MODE != "telegram_sync":
        scheduler.add_job(
            check_dzen_feed_job, "cron", day_of_week=settings.DZEN_POST_DAYS,
            hour=settings.DZEN_POST_HOUR, minute=settings.DZEN_POST_MINUTE,
            coalesce=True, max_instances=1, misfire_grace_time=900,
            kwargs={"session_factory": session_factory, "settings": settings, "bot": bot, "tmdb_client": tmdb_client},
            id="check_dzen_feed", replace_existing=True,
        )

    # Личные уведомления по отслеживаемым фильмам и сериалам (первый запуск через 5 сек)
    scheduler.add_job(
        check_updates_job,
        "interval",
        hours=settings.CHECK_INTERVAL_HOURS,
        next_run_time=now_utc + timedelta(seconds=5),
        kwargs={
            "bot": bot,
            "session_factory": session_factory,
            "tmdb_client": tmdb_client,
            "settings": settings,
        },
        id="check_tmdb_updates",
        replace_existing=True,
    )

    # Проверка напоминаний за 3 дня до даты премьеры (каждые 12 часов)
    scheduler.add_job(
        check_reminders_job,
        "interval",
        hours=12,
        kwargs={"bot": bot, "session_factory": session_factory},
        id="check_upcoming_reminders",
        replace_existing=True,
    )

    # First check at 10:00 Moscow; daytime retries also catch late catalogue updates.
    scheduler.add_job(
        check_episode_reminders_job,
        "cron", hour="10-21", minute=0,
        next_run_time=now_utc + timedelta(seconds=30),
        kwargs={"bot": bot, "session_factory": session_factory,
                "tmdb_client": tmdb_client, "settings": settings},
        id="check_episode_reminders", replace_existing=True, max_instances=1,
    )

    # Публикация отложенных постов в канал (каждые 15 минут, первый запуск через 15 сек)
    queue_interval = max(5, settings.CHANNEL_MIN_POST_INTERVAL_MINUTES)
    scheduler.add_job(
        check_channel_queue_job,
        "interval",
        minutes=queue_interval,
        next_run_time=now_utc + timedelta(seconds=15),
        kwargs={"bot": bot, "session_factory": session_factory, "settings": settings},
        id="check_channel_queue",
        replace_existing=True,
    )

    # Ежедневный утренний дайджест «Что выходит сегодня» (по расписанию)
    scheduler.add_job(
        daily_digest_job,
        "cron",
        hour=settings.DAILY_DIGEST_HOUR,
        minute=30,
        day_of_week=",".join(str(day) for day in range(7) if not (
            settings.DAILY_DIGEST_SKIP_WEEKLY_DAY and settings.WEEKLY_DIGEST_ENABLED and day == settings.WEEKLY_DIGEST_DAY)),
        coalesce=True, max_instances=1, misfire_grace_time=900,
        kwargs={
            "bot": bot,
            "session_factory": session_factory,
            "settings": settings,
            "tmdb_client": tmdb_client,
        },
        id="channel_daily_digest",
        replace_existing=True,
    )

    # Еженедельный дайджест «Главные премьеры недели» (по расписанию)
    scheduler.add_job(
        weekly_digest_job,
        "cron",
        day_of_week=settings.WEEKLY_DIGEST_DAY,
        hour=settings.WEEKLY_DIGEST_HOUR,
        minute=0,
        coalesce=True, max_instances=1, misfire_grace_time=900,
        kwargs={
            "bot": bot,
            "session_factory": session_factory,
            "settings": settings,
            "tmdb_client": tmdb_client,
        },
        id="channel_weekly_digest",
        replace_existing=True,
    )

    from apscheduler.events import EVENT_JOB_MISSED, EVENT_JOB_MAX_INSTANCES
    from bot.services.magazine import SCHEDULE, prepare_job

    def report_skipped_slot(event):
        if event.job_id.startswith("channel_daily_shorts_") and settings.SHORTS_AUTO_PUBLISH and settings.SHORTS_ENABLED:
            times = (event.scheduled_run_times if event.code == EVENT_JOB_MAX_INSTANCES
                     else [event.scheduled_run_time])
            for when in times:
                stamp = when.astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M МСК")
                scheduler.add_job(alert, args=[bot, settings, f"{stamp}. Планировщик пропустил выпуск."])

    scheduler.add_listener(report_skipped_slot, EVENT_JOB_MISSED | EVENT_JOB_MAX_INSTANCES)
    from bot.services.shorts_stock import replenish
    scheduler.add_job(replenish, "cron", minute="6,21,36,51", coalesce=True, max_instances=1,
                      kwargs=dict(session_factory=session_factory, settings=settings, bot=bot),
                      id="shorts_stock", replace_existing=True)
    shorts_slots = getattr(settings, "SHORTS_SCHEDULE_SLOTS", ((10, 0), *SCHEDULE))
    for idx, (sh_hour, sh_min) in enumerate(shorts_slots):
        edition = SCHEDULE.get((sh_hour, sh_min))
        hour, minute = divmod((sh_hour*60+sh_min-90) % 1440, 60)
        scheduler.add_job(prepare_job, "cron", hour=hour, minute=minute,
                          coalesce=True, max_instances=1, misfire_grace_time=600,
                          kwargs=dict(session_factory=session_factory, settings=settings,
                                      mode=f"reserve-{sh_hour:02d}{sh_min:02d}"),
                          id=f"shorts_reserve_{idx}", replace_existing=True)
        if edition:
            hour, minute = divmod(sh_hour*60+sh_min-45, 60)
            scheduler.add_job(prepare_job, "cron", hour=hour, minute=minute,
                              coalesce=True, max_instances=1, misfire_grace_time=600,
                              kwargs=dict(session_factory=session_factory, settings=settings, mode=edition),
                              id=f"magazine_prepare_{edition}", replace_existing=True)
        scheduler.add_job(
            daily_shorts_job,
            "cron",
            hour=sh_hour,
            minute=sh_min,
            coalesce=True, max_instances=1, misfire_grace_time=1800,
            kwargs={
                "bot": bot,
                "session_factory": session_factory,
                "settings": settings,
                "tmdb_client": tmdb_client,
                "edition": edition,
            },
            id=f"channel_daily_shorts_{idx}",
            replace_existing=True,
        )

    if os.getenv("TRAILER_SUBTITLES_ENABLED", "false").strip().lower() in ("true", "1", "yes"):
        scheduler.add_job(
            trailer_subtitles_job,
            "cron",
            hour="*",
            minute=10,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
            kwargs={"bot": bot, "session_factory": session_factory, "settings": settings},
            id="trailer_subtitles_prepare",
            replace_existing=True,
        )

    if settings.INSTAGRAM_POSTING_ENABLED and settings.INSTAGRAM_FEED_ENABLED:
        from bot.services.instagram_feed import instagram_feed_job

        # Later hours retry the same dated slot if Meta or the catalogue was unavailable.
        for weekly, days, hours, minute in (
            (True, "mon", "12-17", 0),
            (False, "tue,fri", "18-22", 30),
        ):
            scheduler.add_job(
                instagram_feed_job, "cron", day_of_week=days, hour=hours, minute=minute,
                coalesce=True, max_instances=1, misfire_grace_time=900,
                kwargs={"bot": bot, "session_factory": session_factory, "settings": settings,
                        "tmdb_client": tmdb_client, "weekly": weekly},
                id="instagram_weekly_carousel" if weekly else "instagram_premiere_poster",
                replace_existing=True,
            )

    if settings.INSTAGRAM_DM_ENABLED:
        from bot.services.instagram_comment_replies import instagram_comment_replies_job
        from bot.services.instagram_publisher import comment_replies_configured

        if comment_replies_configured(settings):
            scheduler.add_job(
                instagram_comment_replies_job, "interval", minutes=5, coalesce=True,
                max_instances=1, kwargs={"settings": settings}, id="instagram_comment_replies",
                replace_existing=True,
            )
        else:
            logger.warning("Instagram comment replies enabled without valid Page credentials")

    # Синхронизация статистики Instagram Reels через AWG VPN (каждые 10 мин)
    async def sync_instagram_stats_job(settings: Settings) -> None:
        from bot.services.social_stats_sync import sync_instagram_stats
        await sync_instagram_stats(settings)

    scheduler.add_job(
        sync_instagram_stats_job,
        "interval",
        minutes=10,
        next_run_time=now_utc + timedelta(seconds=8),
        coalesce=True,
        max_instances=1,
        kwargs={"settings": settings},
        id="sync_instagram_stats",
        replace_existing=True,
    )

    return scheduler
