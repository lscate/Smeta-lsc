FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core poppler-utils wkhtmltopdf \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml readme.md ./
COPY catering_bot ./catering_bot
RUN pip install --no-cache-dir .

COPY data ./data
COPY prompts ./prompts
RUN mkdir -p /app/runtime/output

CMD ["ai-catering-bot"]

