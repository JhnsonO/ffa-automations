FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir requests google-auth google-auth-oauthlib google-api-python-client boto3
COPY gopro_uploader.py ffa_notify.py ./
COPY scripts/xbotgo_scanner.py scripts/xbotgo_sessions.py ./scripts/
COPY railway_scanner ./railway_scanner
ENV PYTHONUNBUFFERED=1
# Two separate scans: one failing never stops the other. The GoPro one is still
# in test mode, so it is not given the GitHub token.
CMD ["sh", "-c", "env -u GH_PAT python -m railway_scanner.shadow; python -m railway_scanner.xbotgo"]
