"""Optional editorial reservation for an existing scheduler slot (Europe/Moscow)."""
import asyncio
from datetime import date, datetime
import json
import os
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from bot.services.shorts_publisher import ShortsPublisher


async def publish_reserved_slot(publisher):
    key = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y%m%d-%H%M")
    slot = Path("/app/output/.shorts-slots") / key
    if not (slot/"approved.json").is_file():
        return False, None
    item = json.loads((slot/"approved.json").read_text())
    if item.get("type") == "evening":
        from bot.services.evening_delivery import publish_evening_short
        result = await publish_evening_short(publisher, reserved=slot)
        return True, result
    return await deliver_premiere(publisher, slot, item)


async def deliver_premiere(publisher, slot, item):
    item["release_date"] = date.fromisoformat(item["release_date"])
    item.setdefault("season_number", None)
    short = ShortsPublisher(publisher.settings, publisher.bot)
    source = slot/"video.mp4"
    from . import shorts_quality as quality
    if not quality.approved(source, item["media_type"], item["tmdb_id"], editions={"premiere"}):
        raise ValueError("Reserved file lacks verified premiere provenance")
    if not await asyncio.to_thread(short.validate_short, source):
        raise ValueError("Reserved video missing or invalid")
    target = short.get_short_cache_path(SimpleNamespace(**item))
    target.parent.mkdir(parents=True, exist_ok=True)
    # The approved file and cache share the output filesystem. Expose only a complete MP4.
    if not target.exists():
        os.link(source, target)
    elif not os.path.samefile(source, target):
        raise FileExistsError(f"Refusing to replace another release at {target.name}")
    quality.receipt(target).write_bytes(quality.receipt(source).read_bytes())
    post = await publisher.create_daily_premiere_short(force_item=item)
    return True, post


def prepare_evening(slot, kind, ident):
    """Pre-render both versions outside the scanner tree, without sending messages."""
    from bot.services import evening_trailer as video
    from bot.services import magazine
    from bot.services.shorts_writer import enabled
    if not enabled() or (slot/"approved.json").exists():
        raise ValueError("Director disabled or slot already approved")
    item = video.tmdb(f"{kind}/{ident}", language="ru-RU", append_to_response="credits,translations")
    release = item.get("first_air_date" if kind == "tv" else "release_date")
    if not release or date.fromisoformat(release) > date.today() or item["id"] != ident:
        raise ValueError("Unconfirmed title")
    title = item.get("name") if kind=="tv" else item["title"]
    item.update(title=title, media_type=kind)
    card = video.from_tmdb(item)
    today = datetime.now(magazine.MSK).date()
    event = magazine.upcoming(item, today) if kind == "tv" else None
    if kind == "tv" and not event:
        raise ValueError("Missing confirmed continuation")
    item.update(studio=card["studio"], event=event)
    manifest = magazine.render(item, slot/"source.mp4", slot, today)
    (slot/"ready.json").write_text(json.dumps(manifest))
    print("Prepared", title, "telegram", manifest["telegram"])


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("slot", type=lambda s: datetime.strptime(s,"%Y%m%d-%H%M"))
    parser.add_argument("kind", choices=("tv","movie"))
    parser.add_argument("ident", type=int)
    args = parser.parse_args()
    prepare_evening(Path("/app/output/.shorts-slots") / args.slot.strftime("%Y%m%d-%H%M"),
                    args.kind, args.ident)
