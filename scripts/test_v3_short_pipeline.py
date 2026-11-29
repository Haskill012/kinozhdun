"""
Тестовая генерация вертикального шортса через обновленный Yandex SpeechKit v3 LiveTTS.
Проверяет синтез речи, точные тайминги субтитров и итоговый рендер MP4.
"""

import os
import sys

for _p in [
    r"C:\Users\cvet7\AppData\Roaming\Python\Python313\site-packages",
    r"C:\Users\cvet7\AppData\Local\Programs\Python\Python313\Lib\site-packages",
]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

import json
import asyncio
from pathlib import Path
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bot.config import Settings
from bot.db.models import ChannelPost
from bot.services.shorts_publisher import ShortsPublisher

async def main():
    settings = Settings.from_env()
    print("=== Параметры SpeechKit ===")
    print(f"MODEL: {settings.YANDEX_SPEECHKIT_MODEL}")
    print(f"VOICE: {settings.YANDEX_SPEECHKIT_VOICE}")
    print(f"ROLE:  {settings.YANDEX_SPEECHKIT_ROLE}")
    print(f"SPEED: {settings.YANDEX_SPEECHKIT_SPEED}")
    print(f"API_KEY: {'[УСТАНОВЛЕН]' if settings.YANDEX_SPEECHKIT_API_KEY else '[НЕТ КЛЮЧА]'}")
    print("===========================")

    publisher = ShortsPublisher(settings)

    # Создаем тестовый премьерный пост
    post = ChannelPost(
        id=777,
        tmdb_id=94605,
        media_type="tv",
        event_type="date_announced",
        title="Аркейн",
        season_number=2,
        air_date=datetime(2026, 11, 9).date(),
        network="Netflix",
        poster_path="/fTlH5NNTXOP96mElp0DaIStRVvK.jpg",
        trailer_url="https://www.youtube.com/watch?v=3Svs_hl897c",
        payload=json.dumps({
            "overview": "Второй сезон легендарной анимационной саги. Напряжение между городами Пилтовер и Заун достигает предела, а противостояние сестер Вай и Джинкс выходит на финальный уровень."
        })
    )

    # Удаляем старый тестовый файл, чтобы гарантировать генерацию с новым слитным нарративом
    cached = publisher.get_short_cache_path(post)
    if cached.exists():
        cached.unlink()
        print(f"Удален предыдущий кэш: {cached}")

    print("\nЗапуск ensure_short_for_post...")
    out_path = await publisher.ensure_short_for_post(post)
    if out_path and out_path.exists():
        size_mb = out_path.stat().st_size / (1024 * 1024)
        dur = publisher.get_media_duration(out_path)
        print(f"\n[УСПЕХ] Тестовый ролик успешно сгенерирован!")
        print(f"Путь к файлу: {out_path}")
        print(f"Размер: {size_mb:.2f} МБ")
        print(f"Длительность: {dur:.2f} сек")
    else:
        print("\n[ОШИБКА] Не удалось сгенерировать ролик.")

if __name__ == "__main__":
    asyncio.run(main())
