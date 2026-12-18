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
    item["release_date"] = date.fromisoformat(item["release_date"])
    item.setdefault("season_number", None)
    short = ShortsPublisher(publisher.settings, publisher.bot)
    source = slot/"video.mp4"
    if not await asyncio.to_thread(short.validate_short, source):
        raise ValueError("Reserved video missing or invalid")
    target = short.get_short_cache_path(SimpleNamespace(**item))
    target.parent.mkdir(parents=True, exist_ok=True)
    # The approved file and cache share the output filesystem. Expose only a complete MP4.
    if not target.exists():
        os.link(source, target)
    elif not os.path.samefile(source, target):
        raise FileExistsError(f"Refusing to replace another release at {target.name}")
    post = await publisher.create_daily_premiere_short(force_item=item)
    return True, post


def prepare_evening(slot, kind, ident):
    """Pre-render both versions outside the scanner tree, without sending messages."""
    from bot.services import evening_trailer as video
    from bot.services.shorts_director import direct
    from bot.services.shorts_writer import enabled
    if not enabled() or (slot/"approved.json").exists():
        raise ValueError("Director disabled or slot already approved")
    item = video.tmdb(f"{kind}/{ident}", language="ru-RU")
    release = item.get("first_air_date" if kind == "tv" else "release_date")
    if not release or date.fromisoformat(release) > date.today() or item["id"] != ident:
        raise ValueError("Unconfirmed title")
    title = item.get("name") if kind=="tv" else item["title"]
    item.update(title=title, media_type=kind)
    card = video.from_tmdb(item)
    facts = dict(title=title, format=kind, tmdb_id=ident, overview=item["overview"], premiere=False)
    telegram = kind == "tv" and item.get("status") == "Returning Series"
    target = slot/"video.mp4"
    variant = slot/"telegram.mp4" if telegram else None
    if not direct(facts, slot/"source.mp4", target, variant):
        raise RuntimeError("Director failed")
    for path in [target, variant]:
        if path and not ShortsPublisher.validate_short(path):
            raise RuntimeError("Invalid export")
    manifest = dict(type="evening", item={k:item[k] for k in ("title","id","media_type","overview","poster_path")},
                    card=dict(studio=card["studio"]), telegram=telegram)
    (slot/"ready.json").write_text(json.dumps(manifest))
    print("Prepared", title, "telegram", telegram)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("slot", type=lambda s: datetime.strptime(s,"%Y%m%d-%H%M"))
    parser.add_argument("kind", choices=("tv","movie"))
    parser.add_argument("ident", type=int)
    args = parser.parse_args()
    prepare_evening(Path("/app/output/.shorts-slots") / args.slot.strftime("%Y%m%d-%H%M"),
                    args.kind, args.ident)
