FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY . .

# Pre-initialize default SQLite database at build time
RUN python database/seed.py

EXPOSE 3000

# Seed/upgrade the mounted database volume on startup (preserves logs_cache)
CMD ["sh", "-c", "python database/seed.py && python server.py"]
