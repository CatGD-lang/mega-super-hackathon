FROM python:3.12-slim

WORKDIR /app

# Установить зависимости отдельным слоем (кешируется при неизменных requirements)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Скопировать исходники
COPY app/ app/
COPY migrations/ migrations/
COPY main.py .

# Папка для БД и логов (монтируется как volume)
RUN mkdir -p data

# config.py не копируется в образ — подаётся через volume или переменные окружения.
# Переменные окружения: BOT_TOKEN, ALLOWED_CHAT_IDS, LOG_LEVEL, LOG_FILE, DATABASE_PATH.

CMD ["python", "main.py"]
