# Автопостинг Shorts в RUTUBE

Сервис следит за каталогом готовых вертикальных роликов и публикует только новые файлы. При первом запуске уже существующие ролики записываются как baseline и не загружаются.

Первичная авторизация (один раз):

```sh
docker compose run --rm rutube-uploader python /app/uploader.py login --timeout 900
```

Скриншот формы входа сохраняется в `data/login.png`. После завершения входа профиль браузера остаётся в `data/profile`. Затем сервис запускается командой:

```sh
docker compose up -d --build
```

Диагностика без публикации: `docker compose run --rm rutube-uploader python /app/uploader.py probe`.
Однократный проход очереди: `docker compose run --rm rutube-uploader python /app/uploader.py once`.
