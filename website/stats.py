import asyncio
import base64
import hmac
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path

import aiohttp
from aiohttp import web

from shared.video_stats import (
    fetch_json as _fetch_json,
    fetch_vk_group_stats,
    fetch_youtube_stats,
    load_history,
    read_json_first,
    record_snapshots,
)
from website import views

logger = logging.getLogger(__name__)

_CACHE: dict = {"ts": 0.0, "data": None}
CACHE_TTL_SECONDS = 600


def _check_basic_auth(request: web.Request) -> bool:
    expected_user = os.getenv("SITE_STATS_USER", "").strip()
    expected_pass = os.getenv("SITE_STATS_PASSWORD", "").strip()
    if not expected_user or not expected_pass:
        return False
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
        user, password = decoded.split(":", 1)
    except Exception:
        return False
    return hmac.compare_digest(user, expected_user) and hmac.compare_digest(password, expected_pass)


def _ro_connect(db_path: Path):
    if not db_path.exists():
        return None
    try:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _collect_local_dbs(data_dir: Path) -> dict:
    stats = {
        "tg_bot": {"users": 0, "users_7d": 0, "tracked": 0, "notifications": 0, "referrals": [], "events": [], "top_titles": [], "recent_posts": []},
        "vk_bot": {"users": 0, "tracked": 0, "notifications": 0, "vk_posts": 0},
        "max_bot": {"users": 0, "tracked": 0, "notifications": 0, "channel_deliveries": 0},
        "site": {"titles": 0, "articles": 0, "last_sync": "—"},
    }

    con = _ro_connect(data_dir / "kinozhdun.db")
    if con:
        try:
            stats["tg_bot"]["users"] = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            stats["tg_bot"]["users_7d"] = con.execute("SELECT COUNT(*) FROM users WHERE created_at >= datetime('now', '-7 days')").fetchone()[0]
            stats["tg_bot"]["tracked"] = con.execute("SELECT COUNT(*) FROM tracked_items").fetchone()[0]
            stats["tg_bot"]["notifications"] = con.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0]
            stats["tg_bot"]["referrals"] = con.execute(
                "SELECT COALESCE(NULLIF(referral_source, ''), 'Прямой вход') AS src, COUNT(*) AS cnt "
                "FROM users GROUP BY src ORDER BY cnt DESC LIMIT 10"
            ).fetchall()
            stats["tg_bot"]["events"] = con.execute(
                "SELECT event_name, COUNT(*) AS cnt FROM analytics_events GROUP BY event_name ORDER BY cnt DESC LIMIT 15"
            ).fetchall()
            stats["tg_bot"]["top_titles"] = con.execute(
                "SELECT title, media_type, COUNT(*) AS cnt FROM tracked_items GROUP BY media_type, tmdb_id ORDER BY cnt DESC LIMIT 10"
            ).fetchall()
            stats["tg_bot"]["recent_posts"] = con.execute(
                "SELECT id, post_type, title, status, COALESCE(published_at, created_at) FROM channel_posts ORDER BY id DESC LIMIT 10"
            ).fetchall()
            stats["vk_bot"]["vk_posts"] = con.execute("SELECT COUNT(*) FROM vk_posts").fetchone()[0]
        except sqlite3.Error as exc:
            logger.warning("stats: kinozhdun.db read error: %s", exc)
        finally:
            con.close()

    for key, fname in (("vk_bot", "kinozhdun_vk.db"), ("max_bot", "kinozhdun_max.db")):
        c = _ro_connect(data_dir / fname)
        if c:
            try:
                stats[key]["users"] = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                stats[key]["tracked"] = c.execute("SELECT COUNT(*) FROM tracked_items").fetchone()[0]
                stats[key]["notifications"] = c.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0]
            except sqlite3.Error as exc:
                logger.warning("stats: %s read error: %s", fname, exc)
            finally:
                c.close()

    mc = _ro_connect(data_dir / "kinozhdun_max_channel.db")
    if mc:
        try:
            stats["max_bot"]["channel_deliveries"] = mc.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0]
        except sqlite3.Error:
            pass
        finally:
            mc.close()

    wc = _ro_connect(data_dir / "website.db")
    if wc:
        try:
            stats["site"]["titles"] = wc.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
            stats["site"]["articles"] = wc.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
            row = wc.execute("SELECT value FROM state WHERE key='last_sync'").fetchone()
            if row and row[0]:
                stats["site"]["last_sync"] = row[0][:19].replace("T", " ")
        except sqlite3.Error:
            pass
        finally:
            wc.close()

    stats["instagram_cache"] = read_json_first([data_dir / "instagram_stats.json"])
    stats["dzen_cache"] = read_json_first([Path("/app/dzen-data/dzen_video_stats.json"), data_dir / "dzen_video_stats.json"])
    return stats


async def _fetch_metrika(session: aiohttp.ClientSession, counter_id: str, token: str) -> dict:
    out = {"ok": False, "error": "", "periods": {}, "sources": [], "landing_pages": [], "goals": []}
    if not counter_id or not token:
        out["error"] = "Не задан SITE_YANDEX_METRIKA_ID или YANDEX_METRIKA_TOKEN"
        return out

    headers = {"Authorization": f"OAuth {token}"}
    api = "https://api-metrika.yandex.net/stat/v1/data"

    for label, d1 in (("today", "today"), ("7d", "7daysAgo"), ("30d", "30daysAgo")):
        res = await _fetch_json(session, api, headers=headers, params={
            "ids": counter_id,
            "metrics": "ym:s:visits,ym:s:users,ym:s:pageviews,ym:s:bounceRate,ym:s:avgVisitDurationSeconds",
            "date1": d1,
            "date2": "today",
        })
        if "_http_error" in res or "_exc" in res or "errors" in res:
            out["error"] = str(res.get("_http_error") or res.get("_exc") or res.get("errors"))
            return out
        totals = res.get("totals") or [0, 0, 0, 0, 0]
        out["periods"][label] = {
            "visits": int(totals[0] or 0),
            "users": int(totals[1] or 0),
            "pageviews": int(totals[2] or 0),
            "bounce": round(float(totals[3] or 0), 1),
            "avg_sec": int(totals[4] or 0),
        }

    # Источники переходов за 30 дней
    src_res = await _fetch_json(session, api, headers=headers, params={
        "ids": counter_id,
        "dimensions": "ym:s:lastsignTrafficSource,ym:s:lastsignSourceEngine",
        "metrics": "ym:s:visits,ym:s:users",
        "date1": "30daysAgo",
        "date2": "today",
        "sort": "-ym:s:visits",
        "limit": 12,
    })
    for row in src_res.get("data") or []:
        dims = row.get("dimensions") or []
        mets = row.get("metrics") or [0, 0]
        s_type = dims[0].get("name") if len(dims) > 0 else "—"
        s_eng = dims[1].get("name") if len(dims) > 1 and dims[1].get("name") else "—"
        out["sources"].append((s_type, s_eng, int(mets[0]), int(mets[1])))

    # Точки входа (включая ?from=dzen / ?from=vk-clips)
    land_res = await _fetch_json(session, api, headers=headers, params={
        "ids": counter_id,
        "dimensions": "ym:s:startURL",
        "metrics": "ym:s:visits,ym:s:users",
        "date1": "30daysAgo",
        "date2": "today",
        "sort": "-ym:s:visits",
        "limit": 12,
    })
    for row in land_res.get("data") or []:
        dims = row.get("dimensions") or []
        mets = row.get("metrics") or [0, 0]
        url = dims[0].get("name") if dims else "—"
        out["landing_pages"].append((url, int(mets[0]), int(mets[1])))

    # Цели сайта (bot_click, watchlist_click, channel_click)
    goals_list = await _fetch_json(
        session,
        f"https://api-metrika.yandex.net/management/v1/counter/{counter_id}/goals",
        headers=headers,
    )
    for g in (goals_list.get("goals") or []):
        gid = g.get("id")
        gname = g.get("name") or f"Goal #{gid}"
        gres = await _fetch_json(session, api, headers=headers, params={
            "ids": counter_id,
            "metrics": f"ym:s:goal{gid}reaches,ym:s:goal{gid}users",
            "date1": "30daysAgo",
            "date2": "today",
        })
        gtot = gres.get("totals") or [0, 0]
        out["goals"].append((gname, gid, int(gtot[0] or 0), int(gtot[1] or 0)))

    out["ok"] = True
    return out


async def _fetch_socials(session: aiohttp.ClientSession) -> dict:
    vk_data = await fetch_vk_group_stats(session)
    res = {
        "vk_members": vk_data["vk_members"],
        "vk_wall": vk_data["vk_wall"],
        "vk_clips": vk_data["vk_clips"],
        "vk_service_missing": vk_data["vk_service_missing"],
        "max_members": None,
        "max_posts": [],
        "tg_members": None,
    }

    max_tok = os.getenv("MAX_BOT_TOKEN", "").strip()
    max_cid = os.getenv("MAX_CHANNEL_ID", "").strip()
    if max_tok and max_cid:
        mc = await _fetch_json(session, f"https://platform-api.max.ru/chats/{max_cid}", headers={"Authorization": max_tok})
        if "participants_count" in mc:
            res["max_members"] = mc["participants_count"]
        mm = await _fetch_json(
            session,
            "https://platform-api.max.ru/messages",
            headers={"Authorization": max_tok},
            params={"chat_id": max_cid, "count": "15"},
        )
        for msg in (mm.get("messages") or []):
            body = msg.get("body") or {}
            txt = (body.get("text") or "").replace("\n", " ").strip()
            ts_ms = int(msg.get("timestamp") or 0)
            dt_str = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%d.%m %H:%M") if ts_ms else "—"
            res["max_posts"].append({
                "date": dt_str,
                "text": txt[:75] or "Пост с медиа",
                "views": int((msg.get("stat") or {}).get("views") or 0),
            })

    tg_tok = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_cid = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
    if tg_tok and tg_cid:
        tg = await _fetch_json(
            session,
            f"https://api.telegram.org/bot{tg_tok}/getChatMemberCount",
            params={"chat_id": tg_cid},
            timeout_s=2.5,
        )
        if tg.get("ok"):
            res["tg_members"] = tg.get("result")

    return res


async def _fetch_rutube_stats(session: aiohttp.ClientSession) -> dict:
    channel_id = os.getenv("RUTUBE_CHANNEL_ID", "37051984").strip()
    out = {"ok": False, "error": "", "followers": None, "videos": []}
    profile, videos = await asyncio.gather(
        _fetch_json(session, f"https://rutube.ru/api/profile/user/{channel_id}/"),
        _fetch_json(session, f"https://rutube.ru/api/video/person/{channel_id}/", params={"page": "1", "per_page": "50"}),
    )
    if profile.get("error"):
        out["error"] = str(profile["error"])
        return out
    out["followers"] = profile.get("subscribers_count")
    for item in videos.get("results") or []:
        raw_ts = item.get("publication_ts") or item.get("created_ts") or ""
        ts = 0
        date_str = "—"
        if raw_ts:
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts = int(dt.timestamp())
                date_str = dt.strftime("%d.%m.%Y %H:%M")
            except ValueError:
                pass
        likes = item.get("likes")
        if isinstance(likes, dict):
            likes = likes.get("count")
        video_id = str(item.get("id") or "")
        out["videos"].append({
            "id": video_id,
            "title": item.get("title") or "Без названия",
            "url": item.get("video_url") or (f"https://rutube.ru/video/{video_id}/" if video_id else "https://rutube.ru/"),
            "date": date_str,
            "ts": ts,
            "views": int(item.get("hits") or 0),
            "likes": int(likes) if likes is not None else None,
            "comments": int(item["comments_count"]) if item.get("comments_count") is not None else None,
            "reposts": None,
            "status": "Опубликовано",
        })
    out["ok"] = not bool(videos.get("error"))
    out["error"] = str(videos.get("error") or "")
    return out


async def collect_stats(config: dict, force: bool = False) -> dict:
    now = time.time()
    if not force and _CACHE["data"] is not None and (now - _CACHE["ts"]) < CACHE_TTL_SECONDS:
        return _CACHE["data"]

    data_dir = Path(config["database"]).parent
    local_task = asyncio.to_thread(_collect_local_dbs, data_dir)

    async with aiohttp.ClientSession() as session:
        metrika_task = _fetch_metrika(session, config.get("yandex_metrika_id", ""), os.getenv("YANDEX_METRIKA_TOKEN", "").strip())
        socials_task = _fetch_socials(session)
        youtube_task = fetch_youtube_stats(session)
        rutube_task = _fetch_rutube_stats(session)
        local_stats, metrika, socials, youtube, rutube = await asyncio.gather(local_task, metrika_task, socials_task, youtube_task, rutube_task)

    def _sync_history():
        record_snapshots(
            data_dir,
            yt=youtube,
            rt=rutube,
            vk_members=socials.get("vk_members"),
            vk_clips=socials.get("vk_clips"),
            ig=local_stats.get("instagram_cache"),
            dz=local_stats.get("dzen_cache"),
            min_interval_sec=540,
            force=force,
        )
        return load_history(data_dir)

    video_history = await asyncio.to_thread(_sync_history)

    payload = {
        "generated_at": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
        "local": local_stats,
        "metrika": metrika,
        "socials": socials,
        "youtube": youtube,
        "rutube": rutube,
        "video_history": video_history,
    }
    _CACHE["ts"] = now
    _CACHE["data"] = payload
    return payload


def _render_html(config: dict, data: dict) -> str:
    loc = data["local"]
    met = data["metrika"]
    soc = data["socials"]
    yt = data.get("youtube") or {}
    rt = data.get("rutube") or {}
    ig = loc.get("instagram_cache") or {}
    dz = loc.get("dzen_cache") or {}

    p7 = met["periods"].get("7d", {})
    p30 = met["periods"].get("30d", {})
    ptod = met["periods"].get("today", {})

    tg_ch = str(soc["tg_members"]) if soc["tg_members"] is not None else "—"
    vk_ch = str(soc["vk_members"]) if soc["vk_members"] is not None else "—"
    max_ch = str(soc["max_members"]) if soc["max_members"] is not None else "—"
    yt_ch = str(yt["followers"]) if yt.get("followers") is not None else "—"
    rt_ch = str(rt["followers"]) if rt.get("followers") is not None else "—"
    ig_ch = str(ig["followers"]) if ig.get("followers") is not None else "—"
    dz_ch = str(dz["subscribers"]) if dz.get("subscribers") is not None else "—"

    def _fmt_num(val) -> str:
        return "—" if val is None else f"{int(val):,}".replace(",", " ")

    def _sum_opt(items: list[dict], field: str) -> int | None:
        vals = [it.get(field) for it in items if it.get(field) is not None]
        return sum(vals) if vals else (0 if items else None)

    yt_videos = yt.get("videos") or []
    rt_videos = rt.get("videos") or []
    vk_clips = soc.get("vk_clips") or []
    ig_videos = ig.get("videos") or []
    dz_videos = dz.get("videos") or []

    platform_specs = [
        ("yt", "YouTube Shorts", yt_ch, yt_videos, "Data API v3 (без репостов)"),
        ("rt", "RUTUBE", rt_ch, rt_videos, "Публичный API RUTUBE"),
        ("vk", "VK Клипы", vk_ch, vk_clips, "VK API video.get"),
        (
            "ig",
            "Instagram Reels",
            ig_ch,
            ig_videos,
            "Лайки/комменты" if ig.get("insights_available") is False else ("Graph API + Insights" if ig.get("ok") else "Синк каждые 10 мин через VPN"),
        ),
        (
            "dz",
            "Дзен (Ролики)",
            dz_ch,
            dz_videos,
            "Дзен Студия (показы + просмотры)" if dz.get("ok") else "Обновляется раз в 30 мин",
        ),
    ]

    plat_rows = []
    tot_vids = 0
    tot_views = 0
    tot_likes = 0
    tot_comments = 0
    tot_reposts = 0
    all_video_rows: list[dict] = []

    for pkey, pname, psubs, plist, pnote in platform_specs:
        v_views = _sum_opt(plist, "views")
        v_likes = _sum_opt(plist, "likes")
        v_comm = _sum_opt(plist, "comments")
        v_rep = _sum_opt(plist, "reposts")

        tot_vids += len(plist)
        tot_views += v_views or 0
        tot_likes += v_likes or 0
        tot_comments += v_comm or 0
        tot_reposts += v_rep or 0

        plat_rows.append(
            f"<tr><td><span class='st-badge st-b-{escape(pkey)}'>{escape(pname)}</span></td>"
            f"<td class='num'>{escape(psubs)}</td>"
            f"<td class='num'>{len(plist)}</td>"
            f"<td class='num'><strong>{_fmt_num(v_views)}</strong></td>"
            f"<td class='num'>{_fmt_num(v_likes)}</td>"
            f"<td class='num'>{_fmt_num(v_comm)}</td>"
            f"<td class='num'>{_fmt_num(v_rep)}</td></tr>"
        )
        for item in plist:
            all_video_rows.append({"pkey": pkey, "pname": pname, **item})

    plat_rows.append(
        f"<tr class='st-total'><td><strong>Итого</strong></td><td class='num'>—</td><td class='num'><strong>{tot_vids}</strong></td>"
        f"<td class='num'><strong>{_fmt_num(tot_views)}</strong></td><td class='num'><strong>{_fmt_num(tot_likes)}</strong></td>"
        f"<td class='num'><strong>{_fmt_num(tot_comments)}</strong></td><td class='num'><strong>{_fmt_num(tot_reposts)}</strong></td></tr>"
    )
    platform_summary_rows = "".join(plat_rows)

    def _video_link(item: dict) -> str:
        t = escape(str(item.get("title") or "Ролик"))
        url = str(item.get("url") or "").strip()
        if url.startswith("https://"):
            return f"<a href='{escape(url)}' target='_blank' rel='noopener' class='st-link'>{t}</a>"
        return t

    all_video_rows.sort(key=lambda x: int(x.get("ts") or 0), reverse=True)

    video_detail_rows = []
    for it in all_video_rows:
        extra = ""
        if it["pkey"] == "dz" and it.get("impressions") is not None:
            extra = f"<br><span class='st-note'>показов: {_fmt_num(it.get('impressions'))}</span>"
        elif it["pkey"] == "ig" and it.get("saved") is not None:
            extra = f"<br><span class='st-note'>сохр: {_fmt_num(it.get('saved'))}</span>"
        video_detail_rows.append(
            f"<tr data-plat='{escape(it['pkey'])}'>"
            f"<td><span class='st-badge st-b-{escape(it['pkey'])}'>{escape(it['pname'])}</span></td>"
            f"<td>{_video_link(it)}</td>"
            f"<td>{escape(str(it.get('date') or '—'))}<br><span class='st-note'>{escape(str(it.get('status') or ''))}</span></td>"
            f"<td class='num'><strong>{_fmt_num(it.get('views'))}</strong>{extra}</td>"
            f"<td class='num'>{_fmt_num(it.get('likes'))}</td>"
            f"<td class='num'>{_fmt_num(it.get('comments'))}</td>"
            f"<td class='num'>{_fmt_num(it.get('reposts'))}</td>"
            f"</tr>"
        )
    video_table_html = "".join(video_detail_rows) or "<tr><td colspan='7'>Видео пока не найдены</td></tr>"
    def _parse_ru_video_ts(item: dict) -> int:
        if item.get("ts"):
            return int(item["ts"])
        raw_d = str(item.get("date") or "").strip().lower()
        months = {"янв": 1, "фев": 2, "мар": 3, "апр": 4, "май": 5, "мая": 5, "июн": 6, "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "нояб": 11, "дек": 12}
        parts = raw_d.split()
        if len(parts) >= 2 and parts[0].isdigit():
            for mk, mv in months.items():
                if parts[1].startswith(mk):
                    try:
                        return int(datetime(datetime.now().year, mv, int(parts[0]), 12, 0, tzinfo=timezone.utc).timestamp())
                    except ValueError:
                        break
        return int(time.time())

    chart_videos = [
        {
            "pkey": it["pkey"],
            "pname": it["pname"],
            "title": str(it.get("title") or "Ролик")[:65],
            "date": str(it.get("date") or ""),
            "ts": _parse_ru_video_ts(it),
            "views": it.get("views"),
            "likes": it.get("likes"),
            "comments": it.get("comments"),
            "reposts": it.get("reposts"),
        }
        for it in all_video_rows
    ]
    chart_payload_json = json.dumps(
        {"history": data.get("video_history") or [], "videos": chart_videos},
        ensure_ascii=False,
    ).replace("</", "<\\/")

    ig_insights_note = (
        "<p class='st-note'>Подсказка по Instagram Reels: сейчас отображаются лайки и комментарии; чтобы подтягивались и просмотры/репосты/сохранения Reels, добавьте право <code>instagram_manage_insights</code> системному пользователю в Meta Business Suite и обновите токен.</p>"
        if ig.get("ok") and ig.get("insights_available") is False
        else ""
    )

    traffic_type_ru = {
        "Direct traffic": "Прямые заходы",
        "Search engine traffic": "Поиск",
        "Recommendation system traffic": "Рекомендации",
        "Link traffic": "По ссылкам с сайтов",
        "Social network traffic": "Соцсети",
        "Messenger traffic": "Мессенджеры",
        "Internal traffic": "Внутренние переходы",
        "Advertising traffic": "Реклама",
        "Cached page traffic": "Сохранённые страницы",
    }
    engine_ru = {
        "Yandex Zen": "Дзен",
    }

    sources_rows = "".join(
        f"<tr><td>{escape(traffic_type_ru.get(s, s))}</td><td>{escape(engine_ru.get(e, e))}</td><td class='num'>{v}</td><td class='num'>{u}</td></tr>"
        for s, e, v, u in met["sources"]
    ) or "<tr><td colspan='4'>Нет данных за 30 дней</td></tr>"

    land_rows = "".join(
        f"<tr><td style='word-break:break-all'>{escape(u)}</td><td class='num'>{v}</td><td class='num'>{usr}</td></tr>"
        for u, v, usr in met["landing_pages"]
    ) or "<tr><td colspan='3'>Нет данных</td></tr>"

    goals_rows = "".join(
        f"<tr><td>{escape(name)}</td><td class='num'>{reaches}</td><td class='num'>{users}</td></tr>"
        for name, _gid, reaches, users in met["goals"]
    ) or "<tr><td colspan='3'>Цели в Метрике не найдены или ещё нет достижений</td></tr>"

    def _human_ref(src: str) -> str:
        s = (src or "").strip()
        if not s or s == "organic":
            return "Прямой запуск / поиск в Telegram"
        if s.startswith("unknown:ref_") or s.startswith("ref_"):
            return "По приглашению друга"
        if "channel" in s:
            return "Из Telegram-канала"
        if "site" in s or "kinojdun" in s:
            return "С сайта kinojdun.ru"
        return s

    event_ru = {
        "channel_link_opened": "Открыли ссылку из Telegram-канала",
        "content_followed_from_channel": "Подписались на релиз из канала",
        "share_link_opened": "Открыли ссылку «Поделиться»",
        "content_followed_from_share": "Подписались на релиз по ссылке друга",
        "content_shared": "Поделились фильмом/сериалом",
        "watchlist_shared": "Поделились списком ожидания",
        "watchlist_link_opened": "Открыли чужой список ожидания",
        "watchlist_item_followed": "Подписались на релиз из списка",
        "watchlist_follow_all": "Подписались на весь список",
    }

    ref_rows = "".join(
        f"<tr><td>{escape(_human_ref(str(src)))}</td><td class='num'>{cnt}</td></tr>"
        for src, cnt in loc["tg_bot"]["referrals"]
    ) or "<tr><td colspan='2'>Нет данных</td></tr>"

    ev_rows = "".join(
        f"<tr><td>{escape(event_ru.get(name, name))}</td><td class='num'>{cnt}</td></tr>"
        for name, cnt in loc["tg_bot"]["events"]
    ) or "<tr><td colspan='2'>Событий пока нет</td></tr>"

    top_rows = "".join(
        f"<tr><td>{escape(title)}</td><td>{escape(mtype)}</td><td class='num'>{cnt}</td></tr>"
        for title, mtype, cnt in loc["tg_bot"]["top_titles"]
    ) or "<tr><td colspan='3'>Отслеживаний пока нет</td></tr>"

    posts_rows = "".join(
        f"<tr><td>#{pid}</td><td>{escape(str(ptype))}</td><td>{escape(str(title))}</td><td>{escape(str(st))}</td><td>{escape(str(dt)[:16])}</td></tr>"
        for pid, ptype, title, st, dt in loc["tg_bot"]["recent_posts"]
    ) or "<tr><td colspan='5'>Постов нет</td></tr>"

    vk_wall_html = ""
    if soc["vk_wall"]:
        wrows = "".join(
            f"<tr><td>{escape(w['date'])}</td><td>{escape(w['text'])}</td><td class='num'>{w['views']}</td><td class='num'>{w['likes']}</td><td class='num'>{w['comments']}</td><td class='num'>{w['reposts']}</td></tr>"
            for w in soc["vk_wall"]
        )
        vk_wall_html = f"<h3>Последние посты на стене ВК</h3><div class='st-table-wrap'><table class='st-table'><thead><tr><th>Дата</th><th>Текст</th><th class='num'>Просмотры</th><th class='num'>Лайки</th><th class='num'>Комменты</th><th class='num'>Репосты</th></tr></thead><tbody>{wrows}</tbody></table></div>"
    elif soc["vk_service_missing"]:
        vk_wall_html = "<p class='st-note'>Для просмотров, лайков и комментариев постов/клипов ВК добавьте <code>VK_SERVICE_TOKEN</code> в <code>.env</code>.</p>"

    max_posts_html = ""
    if soc.get("max_posts"):
        mrows = "".join(
            f"<tr><td>{escape(m['date'])}</td><td>{escape(m['text'])}</td><td class='num'>{m['views']}</td></tr>"
            for m in soc["max_posts"]
        )
        max_posts_html = f"<h3 style='margin-top:18px'>Последние публикации в канале MAX</h3><div class='st-table-wrap'><table class='st-table'><thead><tr><th>Дата</th><th>Текст</th><th class='num'>Просмотры</th></tr></thead><tbody>{mrows}</tbody></table></div>"

    metrika_err = f"<p class='st-warn'>Ошибка Яндекс.Метрики: {escape(met['error'])}</p>" if not met["ok"] else ""

    tot_subs = sum(
        int(x) for x in (soc["tg_members"], soc["vk_members"], soc["max_members"], yt.get("followers"), rt.get("followers"), ig.get("followers"), dz.get("subscribers"))
        if x is not None
    )
    tot_bot_users = loc["tg_bot"]["users"] + loc["vk_bot"]["users"] + loc["max_bot"]["users"]
    tot_tracked = loc["tg_bot"]["tracked"] + loc["vk_bot"]["tracked"] + loc["max_bot"]["tracked"]

    content = f"""
    <style>
      .st-wrap{{max-width:1140px;margin:0 auto;padding:28px 18px 72px}}
      .st-head{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;margin-bottom:20px}}
      .st-head h1{{margin:0;font-size:clamp(24px,3.6vw,34px)}}
      .st-btn{{display:inline-block;padding:9px 15px;border-radius:10px;background:#a7ef46;color:#111;font-weight:700;text-decoration:none;font-size:14px}}
      .st-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-bottom:22px}}
      .st-card{{padding:16px 18px;border:1px solid rgba(255,255,255,.1);border-radius:14px;background:rgba(255,255,255,.03)}}
      .st-card small{{display:block;color:var(--muted,#9aa39d);margin-bottom:5px;font-size:12px;text-transform:uppercase;letter-spacing:.03em}}
      .st-card strong{{font-size:26px;color:#a7ef46;display:block;line-height:1.15;font-variant-numeric:tabular-nums}}
      .st-card span{{font-size:12.5px;color:var(--muted,#9aa39d);display:block;margin-top:4px}}
      .st-tabs{{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:20px;border-bottom:1px solid rgba(255,255,255,.1);padding-bottom:12px}}
      .st-tab{{border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.03);color:#dce4dc;padding:8px 14px;border-radius:10px;cursor:pointer;font-size:14px;font-weight:600}}
      .st-tab.active{{background:#a7ef46;color:#111;border-color:#a7ef46}}
      .st-panel{{display:none}}
      .st-panel.active{{display:block}}
      .st-box{{padding:18px;border:1px solid rgba(255,255,255,.1);border-radius:14px;background:rgba(255,255,255,.02);margin-bottom:18px}}
      .st-box h2{{font-size:17px;margin:0 0 12px}}
      .st-box h3{{font-size:15px;margin:0 0 10px;color:#dce4dc}}
      .st-cols{{display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:18px}}
      .st-table-wrap{{overflow-x:auto}}
      .st-table{{width:100%;border-collapse:collapse;font-size:13.5px}}
      .st-table th,.st-table td{{text-align:left;padding:9px 10px;border-bottom:1px solid rgba(255,255,255,.07);vertical-align:top}}
      .st-table th{{color:var(--muted,#9aa39d);font-weight:600;white-space:nowrap;font-size:12.5px}}
      .st-table th.num,.st-table td.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
      .st-total td{{border-top:2px solid rgba(167,239,70,.35);background:rgba(167,239,70,.05)}}
      .st-note{{color:var(--muted,#9aa39d);font-size:12.5px}}
      .st-warn{{padding:12px 14px;border-radius:10px;background:rgba(255,100,100,.14);border:1px solid rgba(255,100,100,.4);margin-bottom:16px}}
      .st-link{{color:#eaf7da;text-decoration:none;border-bottom:1px solid rgba(234,247,218,.28)}}
      .st-link:hover{{color:#a7ef46;border-color:#a7ef46}}
      .st-filters{{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}}
      .st-pill{{border:1px solid rgba(255,255,255,.15);background:rgba(255,255,255,.04);color:#e9eee9;padding:5px 11px;border-radius:999px;cursor:pointer;font-size:12.5px}}
      .st-pill.active{{background:#a7ef46;color:#111;border-color:#a7ef46;font-weight:700}}
      .st-badge{{display:inline-block;padding:3px 8px;border-radius:999px;font-size:11.5px;font-weight:600;white-space:nowrap}}
      .st-b-yt{{background:rgba(255,68,68,.18);color:#ff8a8a}}
      .st-b-rt{{background:rgba(143,92,255,.18);color:#b99cff}}
      .st-b-vk{{background:rgba(68,138,255,.18);color:#8ab4ff}}
      .st-b-ig{{background:rgba(225,48,108,.18);color:#ff85b3}}
      .st-b-dz{{background:rgba(167,239,70,.16);color:#b7f468}}
      .st-chart-ctrl{{display:flex;flex-wrap:wrap;gap:10px 16px;align-items:center;justify-content:space-between;margin-bottom:10px}}
      .st-chart-grp{{display:flex;flex-wrap:wrap;gap:5px;align-items:center}}
      .st-chart-lbl{{font-size:12px;color:var(--muted,#9aa39d);margin-right:3px}}
      .st-date{{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.18);color:#e9eee9;border-radius:8px;padding:4px 7px;font-size:12.5px}}
      .st-chart-meta{{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;margin:8px 0}}
      .st-legend{{display:flex;flex-wrap:wrap;gap:12px;align-items:center;font-size:12.5px}}
      .st-dot{{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px}}
      .st-canvas-wrap{{position:relative;width:100%;height:280px}}
      .st-canvas-wrap canvas{{width:100%;height:100%;display:block}}
      .st-tip{{position:absolute;pointer-events:none;display:none;z-index:5;background:rgba(16,20,18,.96);border:1px solid rgba(167,239,70,.45);border-radius:10px;padding:8px 11px;font-size:12px;line-height:1.45;color:#f3f7f3;box-shadow:0 8px 24px rgba(0,0,0,.45);max-width:280px}}
    </style>
    <main class="st-wrap">
      <div class="st-head">
        <div>
          <h1>Статистика КиноЖдуна</h1>
          <span class="st-note">Обновлено {escape(data['generated_at'])} · кэш 10 мин</span>
        </div>
        <a class="st-btn" href="/stats?refresh=1">Обновить сейчас</a>
      </div>

      {metrika_err}

      <div class="st-grid">
        <div class="st-card">
          <small>Видео (все площадки)</small>
          <strong>{_fmt_num(tot_views)} просм.</strong>
          <span>{tot_vids} рол. · {_fmt_num(tot_likes)} лайков · {_fmt_num(tot_comments)} комм. · {_fmt_num(tot_reposts)} реп.</span>
        </div>
        <div class="st-card">
          <small>Сайт (30 дней)</small>
          <strong>{_fmt_num(p30.get('visits', 0))} визитов</strong>
          <span>Сегодня: {ptod.get('visits', 0)} · 7 дн: {p7.get('visits', 0)} · Просмотров: {_fmt_num(p30.get('pageviews', 0))}</span>
        </div>
        <div class="st-card">
          <small>Каналы и профили</small>
          <strong>{_fmt_num(tot_subs)} подп.</strong>
          <span>TG {tg_ch} · VK {vk_ch} · MAX {max_ch} · YT {yt_ch} · RT {rt_ch} · IG {ig_ch} · Дзен {dz_ch}</span>
        </div>
        <div class="st-card">
          <small>Боты (TG · VK · MAX)</small>
          <strong>{_fmt_num(tot_bot_users)} юзеров</strong>
          <span>TG {loc['tg_bot']['users']} (+{loc['tg_bot']['users_7d']} за 7д) · Подписок на релизы: {_fmt_num(tot_tracked)}</span>
        </div>
      </div>

      <nav class="st-tabs" id="st-tabs">
        <button type="button" class="st-tab active" data-tab="video" onclick="setTab('video')">Видео и охваты</button>
        <button type="button" class="st-tab" data-tab="site" onclick="setTab('site')">Сайт и Метрика</button>
        <button type="button" class="st-tab" data-tab="bots" onclick="setTab('bots')">Боты и подписки</button>
        <button type="button" class="st-tab" data-tab="posts" onclick="setTab('posts')">Посты каналов</button>
      </nav>

      <section class="st-panel active" id="tab-video">
        <div class="st-box">
          <h2>Сводка по видеоплатформам</h2>
          <div class="st-table-wrap">
            <table class="st-table">
              <thead><tr><th>Платформа</th><th class="num">Подписчики</th><th class="num">Роликов</th><th class="num">Просмотры</th><th class="num">Лайки</th><th class="num">Комменты</th><th class="num">Репосты</th></tr></thead>
              <tbody>{platform_summary_rows}</tbody>
            </table>
          </div>
          {ig_insights_note}
        </div>

        <div class="st-box">
          <h2>График динамики</h2>
          <div class="st-chart-ctrl">
            <div class="st-chart-grp" id="st-mode-grp">
              <button type="button" class="st-pill active" data-mode="history" onclick="setChartOpt('mode','history',this)">Динамика</button>
              <button type="button" class="st-pill" data-mode="videos" onclick="setChartOpt('mode','videos',this)">По датам роликов</button>
            </div>
            <div class="st-chart-grp" id="st-metric-grp">
              <button type="button" class="st-pill active" data-metric="views" onclick="setChartOpt('metric','views',this)">Просмотры</button>
              <button type="button" class="st-pill" data-metric="likes" onclick="setChartOpt('metric','likes',this)">Лайки</button>
              <button type="button" class="st-pill" data-metric="comments" onclick="setChartOpt('metric','comments',this)">Комменты</button>
              <button type="button" class="st-pill" data-metric="reposts" onclick="setChartOpt('metric','reposts',this)">Репосты</button>
              <button type="button" class="st-pill" data-metric="subscribers" onclick="setChartOpt('metric','subscribers',this)">Подписчики</button>
            </div>
          </div>
          <div class="st-chart-ctrl">
            <div class="st-chart-grp" id="st-range-grp">
              <button type="button" class="st-pill" data-range="6h" onclick="setRange('6h',this)">6 ч</button>
              <button type="button" class="st-pill" data-range="24h" onclick="setRange('24h',this)">24 ч</button>
              <button type="button" class="st-pill active" data-range="7d" onclick="setRange('7d',this)">7 дн</button>
              <button type="button" class="st-pill" data-range="30d" onclick="setRange('30d',this)">30 дн</button>
              <button type="button" class="st-pill" data-range="all" onclick="setRange('all',this)">Всё</button>
              <span class="st-chart-lbl" style="margin-left:6px">С</span>
              <input type="date" id="st-from-date" class="st-date" onchange="applyCustomDates()">
              <span class="st-chart-lbl">по</span>
              <input type="date" id="st-to-date" class="st-date" onchange="applyCustomDates()">
            </div>
            <div class="st-chart-grp" id="st-plat-grp">
              <button type="button" class="st-pill active" data-plat="all" onclick="setChartOpt('plat','all',this)">Все</button>
              <button type="button" class="st-pill" data-plat="yt" onclick="setChartOpt('plat','yt',this)">YouTube</button>
              <button type="button" class="st-pill" data-plat="rt" onclick="setChartOpt('plat','rt',this)">RUTUBE</button>
              <button type="button" class="st-pill" data-plat="vk" onclick="setChartOpt('plat','vk',this)">VK</button>
              <button type="button" class="st-pill" data-plat="ig" onclick="setChartOpt('plat','ig',this)">Instagram</button>
              <button type="button" class="st-pill" data-plat="dz" onclick="setChartOpt('plat','dz',this)">Дзен</button>
            </div>
          </div>
          <div class="st-chart-meta">
            <div class="st-legend" id="st-chart-legend"></div>
            <div class="st-note"><span id="st-chart-stat"></span> · <span id="st-chart-hint"></span></div>
          </div>
          <div class="st-canvas-wrap">
            <canvas id="st-chart"></canvas>
            <div class="st-tip" id="st-chart-tip"></div>
          </div>
        </div>

        <div class="st-box">
          <h2>Ролики</h2>
          <div class="st-filters">
            <button type="button" class="st-pill active" onclick="filterVideos('all', this)">Все ({len(all_video_rows)})</button>
            <button type="button" class="st-pill" onclick="filterVideos('yt', this)">YouTube ({len(yt_videos)})</button>
            <button type="button" class="st-pill" onclick="filterVideos('rt', this)">RUTUBE ({len(rt_videos)})</button>
            <button type="button" class="st-pill" onclick="filterVideos('vk', this)">VK Клипы ({len(vk_clips)})</button>
            <button type="button" class="st-pill" onclick="filterVideos('ig', this)">Instagram ({len(ig_videos)})</button>
            <button type="button" class="st-pill" onclick="filterVideos('dz', this)">Дзен ({len(dz_videos)})</button>
          </div>
          <div class="st-table-wrap">
            <table class="st-table" id="st-videos-table">
              <thead><tr><th>Платформа</th><th>Ролик</th><th>Дата</th><th class="num">Просмотры</th><th class="num">Лайки</th><th class="num">Комменты</th><th class="num">Репосты</th></tr></thead>
              <tbody>{video_table_html}</tbody>
            </table>
          </div>
        </div>
      </section>

      <section class="st-panel" id="tab-site">
        <div class="st-box">
          <h2>Трафик сайта за 30 дней (Яндекс.Метрика)</h2>
          <p class="st-note" style="margin:0 0 14px">База сайта: {loc['site']['titles']} фильмов/сериалов · {loc['site']['articles']} новостей · последний синк TMDB: {escape(loc['site']['last_sync'])}</p>
          <div class="st-cols">
            <div>
              <h3>Источники трафика</h3>
              <div class="st-table-wrap">
                <table class="st-table">
                  <thead><tr><th>Тип</th><th>Источник</th><th class="num">Визиты</th><th class="num">Люди</th></tr></thead>
                  <tbody>{sources_rows}</tbody>
                </table>
              </div>
            </div>
            <div>
              <h3>Точки входа (включая ?from=...)</h3>
              <div class="st-table-wrap">
                <table class="st-table">
                  <thead><tr><th>Страница</th><th class="num">Визиты</th><th class="num">Люди</th></tr></thead>
                  <tbody>{land_rows}</tbody>
                </table>
              </div>
            </div>
          </div>
        </div>
        <div class="st-box">
          <h2>Действия на сайте (цели за 30 дней)</h2>
          <div class="st-table-wrap">
            <table class="st-table">
              <thead><tr><th>Действие</th><th class="num">Кликов</th><th class="num">Уникальных людей</th></tr></thead>
              <tbody>{goals_rows}</tbody>
            </table>
          </div>
        </div>
      </section>

      <section class="st-panel" id="tab-bots">
        <div class="st-box">
          <h2>Аудитория ботов</h2>
          <p class="st-note" style="margin:0 0 14px">Telegram: {loc['tg_bot']['users']} юзеров / {loc['tg_bot']['tracked']} подписок · VK: {loc['vk_bot']['users']} / {loc['vk_bot']['tracked']} · MAX: {loc['max_bot']['users']} / {loc['max_bot']['tracked']} · Отправлено уведомлений: {loc['tg_bot']['notifications']}</p>
          <div class="st-cols">
            <div>
              <h3>Источники в Telegram-бот</h3>
              <table class="st-table">
                <thead><tr><th>Источник</th><th class="num">Юзеров</th></tr></thead>
                <tbody>{ref_rows}</tbody>
              </table>
            </div>
            <div>
              <h3>Действия в Telegram-боте</h3>
              <table class="st-table">
                <thead><tr><th>Действие</th><th class="num">Кол-во</th></tr></thead>
                <tbody>{ev_rows}</tbody>
              </table>
            </div>
          </div>
        </div>
        <div class="st-box">
          <h2>Топ отслеживаемых релизов</h2>
          <table class="st-table">
            <thead><tr><th>Название</th><th>Тип</th><th class="num">Подписок</th></tr></thead>
            <tbody>{top_rows}</tbody>
          </table>
        </div>
      </section>

      <section class="st-panel" id="tab-posts">
        <div class="st-box">
          <h2>Лента публикаций</h2>
          <p class="st-note" style="margin:0 0 12px">Постов VK в БД: {loc['vk_bot']['vk_posts']} · Отправок в канал MAX: {loc['max_bot']['channel_deliveries']}</p>
          {vk_wall_html}
          {max_posts_html}
          <h3 style="margin-top:18px">Последние посты Telegram-канала</h3>
          <div class="st-table-wrap">
            <table class="st-table">
              <thead><tr><th>ID</th><th>Тип</th><th>Заголовок</th><th>Статус</th><th>Дата</th></tr></thead>
              <tbody>{posts_rows}</tbody>
            </table>
          </div>
        </div>
      </section>

      <script id="st-chart-data" type="application/json">{chart_payload_json}</script>
      <script>
        function setTab(tab) {{
          document.querySelectorAll('#st-tabs .st-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
          document.querySelectorAll('.st-panel').forEach(p => p.classList.toggle('active', p.id === 'tab-' + tab));
          if (location.hash !== '#' + tab) history.replaceState(null, '', '#' + tab);
          if (tab === 'video' && window.redrawStatsChart) requestAnimationFrame(window.redrawStatsChart);
        }}
        function filterVideos(plat, btn) {{
          document.querySelectorAll('.st-filters .st-pill').forEach(b => b.classList.remove('active'));
          if (btn) btn.classList.add('active');
          document.querySelectorAll('#st-videos-table tbody tr[data-plat]').forEach(tr => {{
            tr.style.display = (plat === 'all' || tr.dataset.plat === plat) ? '' : 'none';
          }});
        }}
        (function() {{
          const raw = JSON.parse(document.getElementById('st-chart-data').textContent || '{{}}');
          const PAL = {{
            total: {{ name: 'Итого', color: '#a7ef46' }},
            yt: {{ name: 'YouTube', color: '#ff6b6b' }},
            rt: {{ name: 'RUTUBE', color: '#9b7cff' }},
            vk: {{ name: 'VK Клипы', color: '#5c9eff' }},
            ig: {{ name: 'Instagram', color: '#ff65a3' }},
            dz: {{ name: 'Дзен', color: '#ffd166' }}
          }};
          const METRIC_NAMES = {{ views: 'Просмотры', likes: 'Лайки', comments: 'Комментарии', reposts: 'Репосты', subscribers: 'Подписчики' }};
          const state = {{ mode: 'history', metric: 'views', range: '7d', plat: 'all', fromTs: null, toTs: null }};
          let renderPoints = [];
          let activeSeries = [];

          window.setChartOpt = function(key, val, btn) {{
            state[key] = val;
            btn.parentElement.querySelectorAll('.st-pill').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            drawChart();
          }};

          window.setRange = function(rng, btn) {{
            state.range = rng;
            state.fromTs = null;
            state.toTs = null;
            document.getElementById('st-from-date').value = '';
            document.getElementById('st-to-date').value = '';
            document.querySelectorAll('#st-range-grp .st-pill').forEach(b => b.classList.remove('active'));
            if (btn) btn.classList.add('active');
            drawChart();
          }};

          window.applyCustomDates = function() {{
            const f = document.getElementById('st-from-date').value;
            const t = document.getElementById('st-to-date').value;
            state.fromTs = f ? Math.floor(new Date(f + 'T00:00:00+03:00').getTime() / 1000) : null;
            state.toTs = t ? Math.floor(new Date(t + 'T23:59:59+03:00').getTime() / 1000) : null;
            if (state.fromTs || state.toTs) {{
              state.range = 'custom';
              document.querySelectorAll('#st-range-grp .st-pill').forEach(b => b.classList.remove('active'));
            }}
            drawChart();
          }};

          function rangeBounds() {{
            if (state.range === 'custom') return [state.fromTs || 0, state.toTs || 9e15];
            const now = Math.floor(Date.now() / 1000);
            const map = {{ '6h': 21600, '24h': 86400, '7d': 604800, '30d': 2592000 }};
            if (map[state.range]) return [now - map[state.range], now + 60];
            return [0, 9e15];
          }}

          function fmtTs(ts, withTime) {{
            const d = new Date((ts + 3 * 3600) * 1000);
            const dd = String(d.getUTCDate()).padStart(2, '0');
            const mm = String(d.getUTCMonth() + 1).padStart(2, '0');
            if (!withTime) return dd + '.' + mm;
            const hh = String(d.getUTCHours()).padStart(2, '0');
            const mi = String(d.getUTCMinutes()).padStart(2, '0');
            return dd + '.' + mm + ' ' + hh + ':' + mi;
          }}

          function fmtVal(n) {{
            return n == null ? '—' : Math.round(n).toLocaleString('ru-RU');
          }}
          function escHtml(s) {{
            return String(s || '').replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
          }}

          function buildData() {{
            const [lo, hi] = rangeBounds();
            const m = state.metric;
            const keys = state.plat === 'all' ? ['yt', 'rt', 'vk', 'ig', 'dz'] : [state.plat];
            if (state.mode === 'history') {{
              let pts = (raw.history || []).filter(p => p.ts >= lo && p.ts <= hi);
              let dailyViews = false;
              if (m === 'views') {{
                dailyViews = true;
                const all = (raw.history || []).slice().sort((a, b) => a.ts - b.ts);
                const closes = new Map();
                const lastKnown = {{}};
                all.forEach(p => {{
                  Object.keys(p.platforms || {{}}).forEach(k => {{
                    const v = p.platforms[k] && p.platforms[k].views;
                    if (v !== null && v !== undefined) lastKnown[k] = v;
                  }});
                  const day = new Date((p.ts + 3 * 3600) * 1000).toISOString().slice(0, 10);
                  const existing = closes.get(day);
                  const values = existing ? {{...existing.values}} : {{}};
                  Object.keys(lastKnown).forEach(k => {{
                    if (values[k] == null || lastKnown[k] > values[k]) values[k] = lastKnown[k];
                  }});
                  closes.set(day, {{ ts: p.ts, values }});
                }});
                const days = Array.from(closes.keys()).sort();
                const daily = [];
                for (let i = 1; i < days.length; i++) {{
                  const cur = closes.get(days[i]);
                  const prev = closes.get(days[i - 1]);
                  const platforms = {{}};
                  const today = new Date((Date.now() / 1000 + 3 * 3600) * 1000).toISOString().slice(0, 10);
                  const publishedToday = {{}};
                  if (days[i] === today) {{
                    (raw.videos || []).forEach(v => {{
                      if (!keys.includes(v.pkey) || v.views == null || !v.ts) return;
                      const publishedDay = new Date((v.ts + 3 * 3600) * 1000).toISOString().slice(0, 10);
                      if (publishedDay === today) publishedToday[v.pkey] = (publishedToday[v.pkey] || 0) + Number(v.views || 0);
                    }});
                  }}
                  keys.forEach(k => {{
                    if (cur.values[k] == null || prev.values[k] == null) return;
                    const observedGrowth = Math.max(0, cur.values[k] - prev.values[k]);
                    platforms[k] = {{ views: Math.max(observedGrowth, publishedToday[k] || 0) }};
                  }});
                  daily.push({{ ts: cur.ts, platforms }});
                }}
                pts = daily.filter(p => p.ts >= lo && p.ts <= hi);
              }}
              const series = [];
              if (state.plat === 'all') {{
                series.push({{
                  key: 'total', name: PAL.total.name, color: PAL.total.color, fill: true,
                  vals: pts.map(p => {{
                    let s = 0, has = false;
                    keys.forEach(k => {{
                      const v = p.platforms && p.platforms[k] ? p.platforms[k][m] : null;
                      if (v !== null && v !== undefined) {{ s += v; has = true; }}
                    }});
                    return has ? s : null;
                  }})
                }});
              }}
              keys.forEach(k => {{
                const vals = pts.map(p => (p.platforms && p.platforms[k] && p.platforms[k][m] != null) ? p.platforms[k][m] : null);
                if (vals.some(v => v !== null)) {{
                  series.push({{ key: k, name: PAL[k].name, color: PAL[k].color, fill: state.plat !== 'all', vals }});
                }}
              }});
              return {{
                xLabels: pts.map(p => fmtTs(p.ts, state.range === '6h' || state.range === '24h' || pts.length <= 16)),
                titles: pts.map(p => fmtTs(p.ts, true) + ' MSK'),
                series,
                hint: dailyViews
                  ? (pts.length ? 'Просмотры за каждый день (МСК)' : 'Для расчёта нужны данные минимум за два дня')
                  : (pts.length < 2 ? 'Снимки пишутся каждые 10 мин' : ('Точек: ' + pts.length))
              }};
            }} else {{
              const metricKey = m === 'subscribers' ? 'views' : m;
              let vids = (raw.videos || []).filter(v => (state.plat === 'all' || v.pkey === state.plat) && v.ts >= lo && v.ts <= hi);
              vids.sort((a, b) => a.ts - b.ts);
              return {{
                xLabels: vids.map(v => fmtTs(v.ts, false)),
                titles: vids.map(v => v.pname + ': ' + v.title + ' (' + v.date + ')'),
                series: [{{
                  key: state.plat === 'all' ? 'total' : state.plat,
                  name: METRIC_NAMES[metricKey],
                  color: (PAL[state.plat] || PAL.total).color,
                  fill: true,
                  vals: vids.map(v => v[metricKey] != null ? v[metricKey] : 0),
                  vids
                }}],
                hint: m === 'subscribers' ? 'Показаны просмотры (подписчики — в «Рост во времени»)' : ('Роликов: ' + vids.length)
              }};
            }}
          }}

          function drawChart() {{
            const canvas = document.getElementById('st-chart');
            const wrap = canvas.parentElement;
            if (!wrap || wrap.offsetParent === null) return;
            const dpr = window.devicePixelRatio || 1;
            const W = Math.max(300, wrap.clientWidth);
            const H = wrap.clientHeight || 280;
            canvas.width = W * dpr;
            canvas.height = H * dpr;
            const ctx = canvas.getContext('2d');
            ctx.scale(dpr, dpr);
            ctx.clearRect(0, 0, W, H);

            const built = buildData();
            activeSeries = built.series;
            renderPoints = built.titles.map((t, i) => ({{ title: t, label: built.xLabels[i], x: 0 }}));
            document.getElementById('st-chart-hint').textContent = built.hint;

            const legEl = document.getElementById('st-chart-legend');
            legEl.innerHTML = activeSeries.map(s => {{
              const clean = s.vals.filter(v => v !== null);
              const last = clean.length ? clean[clean.length - 1] : null;
              return `<span><i class="st-dot" style="background:${{s.color}}"></i>${{s.name}}: <b>${{fmtVal(last)}}</b></span>`;
            }}).join('');

            const statEl = document.getElementById('st-chart-stat');
            if (activeSeries.length && activeSeries[0].vals.length) {{
              const clean = activeSeries[0].vals.filter(v => v !== null);
              if (state.mode === 'history' && state.metric === 'views' && clean.length) {{
                const last = clean[clean.length - 1];
                const change = clean.length >= 2 ? last - clean[clean.length - 2] : null;
                statEl.innerHTML = 'За последний день: <b style="color:#a7ef46">' + fmtVal(last) + '</b>'
                  + (change == null ? '' : ' · к предыдущему: <b style="color:'
                    + (change >= 0 ? '#a7ef46' : '#ff8c8c') + '">' + (change >= 0 ? '+' : '') + fmtVal(change) + '</b>');
              }} else if (state.mode === 'history' && clean.length >= 2) {{
                const diff = clean[clean.length - 1] - clean[0];
                statEl.innerHTML = 'Прирост: <b style="color:#a7ef46">' + (diff >= 0 ? '+' : '') + fmtVal(diff) + '</b>';
              }} else if (state.mode === 'videos') {{
                const sum = clean.reduce((a, b) => a + b, 0);
                statEl.innerHTML = 'Сумма: <b style="color:#a7ef46">' + fmtVal(sum) + '</b>';
              }} else {{
                statEl.innerHTML = clean.length ? 'Сейчас: <b style="color:#a7ef46">' + fmtVal(clean[0]) + '</b>' : '';
              }}
            }} else {{
              statEl.textContent = 'Нет данных';
            }}

            const allNums = [];
            activeSeries.forEach(s => s.vals.forEach(v => {{ if (v !== null) allNums.push(v); }}));
            if (!allNums.length || !renderPoints.length) {{
              ctx.fillStyle = '#9aa39d';
              ctx.font = '13px sans-serif';
              ctx.textAlign = 'center';
              ctx.fillText('Нет точек за выбранный период — переключитесь на «По датам роликов»', W / 2, H / 2);
              return;
            }}

            const padL = 52, padR = 16, padT = 16, padB = 30;
            const cw = W - padL - padR;
            const ch = H - padT - padB;
            let maxV = Math.max(...allNums, 1);
            const step = Math.pow(10, Math.floor(Math.log10(maxV)));
            maxV = Math.ceil(maxV / step) * step;

            ctx.strokeStyle = 'rgba(255,255,255,0.08)';
            ctx.lineWidth = 1;
            ctx.fillStyle = '#9aa39d';
            ctx.font = '11px sans-serif';
            ctx.textAlign = 'right';
            for (let g = 0; g <= 4; g++) {{
              const y = padT + (ch * g) / 4;
              const val = maxV * (1 - g / 4);
              ctx.beginPath();
              ctx.moveTo(padL, y);
              ctx.lineTo(W - padR, y);
              ctx.stroke();
              ctx.fillText(Math.round(val).toLocaleString('ru-RU'), padL - 8, y + 4);
            }}

            const n = renderPoints.length;
            renderPoints.forEach((pt, i) => {{
              pt.x = n === 1 ? padL + cw / 2 : padL + (cw * i) / (n - 1);
            }});

            ctx.textAlign = 'center';
            const labelStep = Math.max(1, Math.ceil(n / 7));
            renderPoints.forEach((pt, i) => {{
              if (i % labelStep === 0 || i === n - 1) {{
                ctx.fillText(pt.label, pt.x, H - 8);
              }}
            }});

            activeSeries.forEach(s => {{
              const coords = [];
              s.vals.forEach((v, i) => {{
                if (v !== null) {{
                  const y = padT + ch * (1 - v / maxV);
                  coords.push({{ x: renderPoints[i].x, y, v, idx: i }});
                }}
              }});
              if (!coords.length) return;
              if (s.fill && coords.length >= 2) {{
                const grad = ctx.createLinearGradient(0, padT, 0, padT + ch);
                grad.addColorStop(0, s.color + '44');
                grad.addColorStop(1, s.color + '02');
                ctx.beginPath();
                ctx.moveTo(coords[0].x, padT + ch);
                coords.forEach(c => ctx.lineTo(c.x, c.y));
                ctx.lineTo(coords[coords.length - 1].x, padT + ch);
                ctx.closePath();
                ctx.fillStyle = grad;
                ctx.fill();
              }}
              ctx.strokeStyle = s.color;
              ctx.lineWidth = 2.4;
              ctx.beginPath();
              coords.forEach((c, idx) => idx === 0 ? ctx.moveTo(c.x, c.y) : ctx.lineTo(c.x, c.y));
              ctx.stroke();
              coords.forEach(c => {{
                ctx.beginPath();
                ctx.arc(c.x, c.y, n <= 20 ? 4 : 2.5, 0, Math.PI * 2);
                ctx.fillStyle = s.color;
                ctx.fill();
              }});
            }});
          }}

          window.redrawStatsChart = drawChart;
          const canvas = document.getElementById('st-chart');
          const tip = document.getElementById('st-chart-tip');
          function showTip(clientX) {{
            if (!renderPoints.length || !activeSeries.length) {{ tip.style.display = 'none'; return; }}
            const rect = canvas.getBoundingClientRect();
            const mx = clientX - rect.left;
            let bestIdx = 0, bestDist = Infinity;
            renderPoints.forEach((pt, i) => {{
              const d = Math.abs(pt.x - mx);
              if (d < bestDist) {{ bestDist = d; bestIdx = i; }}
            }});
            const lines = ['<b>' + escHtml(renderPoints[bestIdx].title) + '</b>'];
            activeSeries.forEach(s => {{
              const v = s.vals[bestIdx];
              if (v !== null && v !== undefined) {{
                lines.push(`<span style="color:${{s.color}}">●</span> ${{s.name}}: <b>${{fmtVal(v)}}</b>`);
              }}
            }});
            tip.innerHTML = lines.join('<br>');
            tip.style.display = 'block';
            const left = Math.min(rect.width - tip.offsetWidth - 8, Math.max(8, renderPoints[bestIdx].x + 12));
            tip.style.left = left + 'px';
            tip.style.top = '12px';
          }}
          canvas.addEventListener('mousemove', e => showTip(e.clientX));
          canvas.addEventListener('touchstart', e => {{ if (e.touches[0]) showTip(e.touches[0].clientX); }}, {{ passive: true }});
          canvas.addEventListener('mouseleave', () => {{ tip.style.display = 'none'; }});
          window.addEventListener('resize', drawChart);
          const initTab = (location.hash || '').replace('#', '');
          if (['video', 'site', 'bots', 'posts'].includes(initTab)) setTab(initTab);
          drawChart();
        }})();
      </script>
    </main>
    """
    return views.layout(config, "Статистика КиноЖдуна", "Закрытая статистика проекта.", content, noindex=True)


async def stats_handler(request: web.Request, config: dict) -> web.Response:
    if not _check_basic_auth(request):
        return web.Response(
            status=401,
            text="Требуется авторизация",
            headers={
                "WWW-Authenticate": 'Basic realm="Kinojdun Stats"',
                "X-Robots-Tag": "noindex, nofollow",
                "Cache-Control": "no-store",
            },
        )
    force = request.query.get("refresh") == "1"
    data = await collect_stats(config, force=force)
    return web.Response(
        text=_render_html(config, data),
        content_type="text/html",
        headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"},
    )
