FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    FREIGHT_AB_DB_PATH=/app/data/freight_bid_ab.sqlite3 \
    FREIGHT_AB_POLICY_PATH=/app/configs/ab_guardrail_policy.json

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests
COPY src ./src

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "freight_bid_ab.server", "--host", "0.0.0.0", "--port", "8000"]
