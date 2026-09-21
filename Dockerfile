FROM python:3.12-slim

WORKDIR /app

# Install dependencies first so Docker can cache this layer between deploys.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py telegram_bot.py ./

# Unbuffered output so logs show up immediately in the platform's log viewer.
ENV PYTHONUNBUFFERED=1

CMD ["python", "telegram_bot.py"]
