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
