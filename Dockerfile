FROM python:3.11-slim

# Установка переменных окружения для Python
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Moscow

# Рабочая директория
WORKDIR /app

# libgomp нужен onnxruntime (RapidOCR)
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*

# Установка зависимостей
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# rapidocr подтягивает opencv-python (нужен libxcb) — оставляем только headless-сборку
RUN pip uninstall -y opencv-python && pip install --no-cache-dir --force-reinstall opencv-python-headless==4.11.0.86

# Копирование исходного кода приложения
COPY bot/ ./bot/
COPY scenora/guide.wav ./scenora/guide.wav
COPY website/ ./website/
COPY shared/ ./shared/
COPY max_bot/ ./max_bot/
COPY vk_bot/ ./vk_bot/

# Создание директории для базы данных и шортсов
RUN mkdir -p /app/data /app/output

# Запуск бота
CMD ["python", "-m", "bot"]
