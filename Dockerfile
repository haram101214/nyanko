FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 COOKIE_SECURE=1 PRIVATE_DATA_DIR=/app/private-data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 appuser
COPY backend ./backend
COPY site ./site
COPY LICENSE.txt ./LICENSE.txt
RUN mkdir -p /app/private-data && chown -R appuser:appuser /app
USER appuser
EXPOSE 10000
CMD ["sh", "-c", "exec uvicorn main:app --app-dir backend --host 0.0.0.0 --port ${PORT:-10000} --workers 1 --no-access-log"]
