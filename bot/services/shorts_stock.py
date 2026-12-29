"""Rolling verified stock, outside the upload scanners. Only the scheduler publishes."""
import asyncio
from datetime import date, datetime, timedelta
import json
import logging
from pathlib import Path
import shutil
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import func, select
from bot.db.models import TrackedItem, ChannelPost
from . import magazine as m
from .evening_delivery import franchise, recommendation_history, recent_titles

LOG = logging.getLogger(__name__)
SLOTS = {"story": (19, 0), "premiere": (10, 0), "news": (12, 30), "fresh": (0, 0)}
ROOT = Path("/app/output/.magazine/stock-v2")


async def history(factory):
    publisher = SimpleNamespace(session_factory=factory)
    seen, _ = await recommendation_history(publisher)
    recent = await recent_titles(publisher)
    async with factory() as session:
        seen["cached"] = {}
        rows = await session.execute(select(ChannelPost.id, ChannelPost.media_type, ChannelPost.tmdb_id)
                                    .where(ChannelPost.post_type == "premiere",
                                           ChannelPost.status == "generation_failed"))
        for post_id, kind, ident in rows:
            path = Path(f"/app/output/autonomous_shorts/gen_{post_id}/trailer_hd.mp4")
            if path.is_file() and kind in ("movie", "tv"):
                seen["cached"].setdefault((kind, ident), []).append(path)
                seen[kind].discard(ident)
        for kind, ident in await session.execute(select(ChannelPost.media_type, ChannelPost.tmdb_id)
                                               .where(ChannelPost.status != "generation_failed",
                                                      ChannelPost.post_type.in_(("premiere", "evening_recommendation")))):
            if kind in ("movie", "tv"):
                seen[kind].add(ident)
        pairs = await session.execute(select(TrackedItem.media_type, TrackedItem.tmdb_id, func.count())
                                      .group_by(TrackedItem.media_type, TrackedItem.tmdb_id))
        seen["followers"] = {(kind, ident): count for kind, ident, count in pairs}
        seen["last"] = await session.scalar(select(ChannelPost.media_type).where(
            ChannelPost.status == "published", ChannelPost.post_type.in_(("premiere", "evening_recommendation")))
            .order_by(ChannelPost.published_at.desc()).limit(1))
    return seen, recent


def plan(now):
    for offset in range(3):
        for mode, at in SLOTS.items():
            passed = mode != "fresh" and (now.hour, now.minute) >= at
            yield mode, now.date()+timedelta(days=offset+int(passed))


def entries():
    for path in sorted(ROOT.glob("*/*/magazine.json")):
        try:
            day, mode = path.parent.parent.name.split("_")
            if mode in SLOTS:
                yield date.fromisoformat(day), mode, path.parent, json.loads(path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            LOG.warning("Invalid stock file %s", path)


def valid(day, mode, folder, data, seen, recent, today):
    try:
        item = data["item"]
        kind = item["media_type"]
        expected = "story" if mode == "fresh" else mode
        if (day < today-timedelta(days=3) or data["card"]["edition"] != expected
                or item["id"] in seen[kind] or franchise(item["title"]) in recent):
            return False
        if mode == "fresh" and not 0 <= (today-date.fromisoformat(item["release"])).days <= 14:
            return False
        if mode == "premiere" and date.fromisoformat(item["release"]) < today:
            return False
        if mode == "news" and date.fromisoformat(item["event"]["day"]) <= today:
            return False
        return m.ready(folder, data)
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        return False


def take(mode, seen, recent, today):
    for day, kind, folder, data in entries():
        if kind != mode or (mode != "fresh" and day > today+timedelta(days=3)):
            continue
        if valid(day, mode, folder, data, seen, recent, today):
            try:
                if m.still_valid(data, today):
                    return folder, data
            except (ValueError, KeyError, TypeError, OSError, RuntimeError):
                LOG.warning("Cannot reconfirm %s", folder)
    return None


async def count_remaining(factory):
    seen, recent = await history(factory)
    today = datetime.now(m.MSK).date()
    def count():
        total = 0
        for day, mode, folder, data in entries():
            if valid(day, mode, folder, data, seen, recent, max(today, day)):
                reserve_item(data, seen, recent)
                total += 1
        return total
    return await asyncio.to_thread(count)


def reserve_item(data, seen, recent):
    item = data["item"]
    seen[item["media_type"]].add(item["id"])
    recent.add(franchise(item["title"]))
    seen["last"] = item["media_type"]


def fill(seen, recent, requested=None, count=1):
    import fcntl
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT/".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        now = datetime.now(m.MSK)
        today = now.date()
        targets = list(plan(now))
        filled = set()
        for day, mode, folder, data in entries():
            if day < today-timedelta(days=4):
                shutil.rmtree(folder)
                continue
            if valid(day, mode, folder, data, seen, recent, max(day, today)):
                reserve_item(data, seen, recent)
                # Carry unused backups forward without producing a fourth copy at midnight.
                if mode == "fresh":
                    target = next((t for t in targets if t[0] == mode and t not in filled), None)
                    if target:
                        filled.add(target)
                elif (mode, day) in targets:
                    filled.add((mode, day))
        LOG.info("Stock %s/12", len(filled))
        if requested in SLOTS:
            targets.sort(key=lambda pair: pair[0] != requested)
        m.writer.budget()
        blocked, _ = m.blocked()
        failed = {mode for mode in SLOTS if "stock-v2:"+mode in blocked}
        for mode, day in targets:
            if (mode, day) in filled or mode in failed:
                continue
            used, cap, *_ = m.writer.budget()
            if used >= cap or count <= 0:
                break
            if shutil.disk_usage(ROOT).free < 2_000_000_000:
                LOG.warning("Stock paused: disk space below 2 GB")
                break
            folder = ROOT / f"{day}_{mode}" / uuid4().hex
            LOG.info("Preparing %s %s", day, mode)
            count -= 1
            try:
                m.prepare(folder, mode, dict(seen, target=day), recent, today)
                if not (folder/"magazine.json").is_file():
                    failed.add(mode)
                    m.reject("stock-v2:"+mode, 2)
                    continue
                data = json.loads((folder/"magazine.json").read_text(encoding="utf8"))
                if not valid(day, mode, folder, data, seen, recent, max(day, today)):
                    failed.add(mode)
                    m.reject("stock-v2:"+mode, 2)
                    continue
                reserve_item(data, seen, recent)
                filled.add((mode, day))
                LOG.info("Stock %s/12 ready %s %s %s", len(filled), day, mode, data["item"]["title"])
            except Exception:
                LOG.exception("Stock build failed %s", mode)
                failed.add(mode)


async def replenish(session_factory, settings, mode=None, bot=None, count=1):
    if not (m.writer.enabled() and settings.CHANNEL_POSTING_ENABLED and settings.CHANNEL_AUTO_PUBLISH
            and settings.SHORTS_ENABLED and settings.SHORTS_AUTO_PUBLISH and settings.TELEGRAM_CHANNEL_ID):
        return
    seen, recent = await history(session_factory)
    await asyncio.to_thread(fill, seen, recent, mode, count)
    if bot:
        from .shorts_alerts import alert
        used, cap, cost, threshold = await asyncio.to_thread(m.writer.budget, True)
        if threshold:
            await alert(bot, settings, f"Бюджет сценариев достиг {threshold}%. Потрачено {used}/{cap} попыток. "
                        f"Оценка по сохранённым ответам DeepSeek — ${cost:.2f}. Ошибки могут увеличить расходы.")


async def main():
    from bot.config import Settings
    from bot.db.engine import create_db_engine, get_session_factory
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--fill", type=int, choices=range(1, 13))
    args = parser.parse_args()
    settings = Settings.from_env()
    engine = create_db_engine(settings.DATABASE_URL)
    try:
        factory = get_session_factory(engine)
        if args.fill:
            await replenish(factory, settings, count=args.fill)
        seen, recent = await history(factory)
        today = datetime.now(m.MSK).date()
        for day, mode, folder, data in entries():
            if valid(day, mode, folder, data, seen, recent, max(day, today)):
                print(day, mode, data["item"]["title"], data["item"]["release"])
        print("Budget", m.writer.budget())
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
