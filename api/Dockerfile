FROM python:3.12-slim
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Cloud Run injects PORT and ignores EXPOSE; the default keeps local runs working.
ENV PORT=8080
EXPOSE 8080

# Shell form so ${PORT} expands. One worker on purpose: the free tier gives
# very little CPU, and /score is a long sleepy loop rather than a hot path.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --timeout-keep-alive 75
