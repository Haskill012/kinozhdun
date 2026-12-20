from shared import video_stats as vs


def _yt(items):
    return {
        "ok": True,
        "followers": 10,
        "videos": [
            {"id": vid, "views": views, "likes": 0, "comments": 0, "reposts": None, "ts": 1}
            for vid, views in items.items()
        ],
    }


def test_daily_video_views_counts_per_video_growth(tmp_path, monkeypatch):
    clock = {"now": 1_800_000_000}
    monkeypatch.setattr(vs.time, "time", lambda: clock["now"])

    # день 1: два ролика, два снимка за день (дневным срезом считается последний)
    vs.record_snapshots(tmp_path, yt=_yt({"a": 100, "b": 50}), force=True)
    clock["now"] += 3600
    vs.record_snapshots(tmp_path, yt=_yt({"a": 140, "b": 60}), force=True)

    # день 2: c — новый ролик (все его просмотры идут в этот день)
    clock["now"] += 86400
    vs.record_snapshots(tmp_path, yt=_yt({"a": 180, "b": 70, "c": 30}), force=True)

    # день 3: b выпал из топ-25 — его не вычитаем и не считаем
    clock["now"] += 86400
    vs.record_snapshots(tmp_path, yt=_yt({"a": 200, "c": 45}), force=True)

    daily = vs.load_daily_video_views(tmp_path)
    assert len(daily) == 2
    assert daily[0]["platforms"]["yt"]["views"] == 80  # 40 + 10 + 30
    assert daily[1]["platforms"]["yt"]["views"] == 35  # 20 + 15
    assert daily[0]["ts"] < daily[1]["ts"]


def test_daily_video_views_survives_drop_of_snapshot_aggregate(tmp_path, monkeypatch):
    """Агрегат-сумма может упасть из-за ротации топ-25, дневной прирост — нет."""
    clock = {"now": 1_800_000_000}
    monkeypatch.setattr(vs.time, "time", lambda: clock["now"])

    vs.record_snapshots(tmp_path, yt=_yt({"a": 100, "b": 50, "old": 500}), force=True)
    clock["now"] += 86400
    # old выпал, новый new набрал 60: сумма агрегата упала на 340
    vs.record_snapshots(tmp_path, yt=_yt({"a": 120, "b": 55, "new": 60}), force=True)

    history = vs.load_history(tmp_path)
    assert history[-1]["platforms"]["yt"]["views"] == 235
    assert history[0]["platforms"]["yt"]["views"] == 650

    daily = vs.load_daily_video_views(tmp_path)
    assert daily[-1]["platforms"]["yt"]["views"] == 85  # 20 + 5 + 60
