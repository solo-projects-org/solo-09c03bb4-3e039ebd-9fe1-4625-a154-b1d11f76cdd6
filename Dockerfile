FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATABASE_PATH=/app/data/archive.db \
    DEMO_DIR=/app/demo

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY seed.py ./seed.py
COPY demo ./demo

RUN mkdir -p /app/data

EXPOSE 8000

# seed.py creates the schema and, only when the data volume is empty, loads
# the demo fixtures; on restarts with existing data it leaves the archive
# untouched.  The web process only serves; imports are done via the UI or CLI.
CMD ["sh", "-c", "python seed.py --demo-dir /app/demo && exec gunicorn --bind 0.0.0.0:8000 --workers 2 --access-logfile - app.wsgi:app"]
