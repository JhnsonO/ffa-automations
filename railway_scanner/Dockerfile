FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir requests google-auth google-auth-oauthlib google-api-python-client boto3
COPY gopro_uploader.py ffa_notify.py ./
COPY railway_scanner ./railway_scanner
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "railway_scanner.shadow"]
