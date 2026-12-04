# КиноЖдун · Scenora

Источник шаблона visual-chatsnap: ee7238345d7f9cdc8fa192ea2886265214731d04, MIT (LICENSE.scenora). Готовые app.js и app.css включены для автономной выкладки. Для пересборки: checkout этой версии в vendor, Node 22, react/react-dom 19, esbuild и Tailwind 3.4.17; node bundle.mjs, затем tailwindcss -i style.css -o app.css --content './vendor/src/features/studio/components/**/*.{tsx,ts},./screen.tsx' --minify.

На сервере создать очередь в output/.scenora/queue (root:1201, режим 2770), задать SCENORA_QUEUE абсолютным путём на хосте и запустить docker compose -p kinojdun-scenora -f compose.worker.yml up -d. У бота включить SCENORA_GUIDE_ENABLED=1 и поместить guide.wav в /app/scenora/. В продакшене волновой файл — единая заранее синтезированная реплика SpeechKit v3. Для отключения убрать флаг и пересоздать только контейнер бота.

Для редакционного слота штатный планировщик проверяет output/.shorts-slots/YYYYMMDD-HHMM/approved.json (время Москвы). Файл содержит данные force_item, рядом находится проверенный video.mp4. Размещать JSON последним. Каталог и его содержимое должны быть доступны для записи только оператору. Без зарезервированного выпуска планировщик работает в обычном режиме.
