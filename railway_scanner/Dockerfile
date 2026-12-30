FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir requests google-auth google-auth-oauthlib google-api-python-client boto3
COPY gopro_uploader.py ffa_notify.py ./
COPY scripts/xbotgo_scanner.py scripts/xbotgo_sessions.py ./scripts/
COPY railway_scanner ./railway_scanner
ENV PYTHONUNBUFFERED=1
# Two separate scans: one failing never stops the other. The GoPro one is only
# live when GOPRO_LIVE=1.
CMD ["sh", "-c", "python -m railway_scanner.live; g=$?; python -m railway_scanner.xbotgo; x=$?; exit $((g || x))"]
