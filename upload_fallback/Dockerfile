FROM python:3.12-alpine
WORKDIR /app
COPY upload_fallback ./upload_fallback
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "upload_fallback.watch"]
