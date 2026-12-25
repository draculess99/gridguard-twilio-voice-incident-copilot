# GridGuard Twilio relay: the hosted ConversationRelay service ONLY.
# The image deliberately contains no dashboard (no streamlit_app.py, app.py, run.py or twilio_voice_tab.py),
# no data, no tests and no .env, so the dashboard cannot be served from this deployment.
# Railway builds a root Dockerfile automatically and prefers it over auto-detection.
FROM python:3.12-slim

# 0.0.0.0: reachable through the platform's proxy. A non-loopback bind also puts the relay in "public mode",
# in which the offline simulator route is never registered (see docs/TWILIO_RELAY.md).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GRIDGUARD_RELAY_HOST=0.0.0.0

WORKDIR /app

# Dependencies first (cached layer), pinned to the versions the relay was tested with.
COPY requirements-relay.txt constraints-relay.txt ./
RUN pip install -r requirements-relay.txt -c constraints-relay.txt

# Only what the relay imports: the voice package plus the two shared modules it uses.
COPY backend/__init__.py backend/llm_providers.py backend/token_meter.py backend/
COPY backend/voice/ backend/voice/

# The platform supplies PORT. Secrets (TWILIO_AUTH_TOKEN, GRIDGUARD_EXPORT_TOKEN, GROQ_API_KEY) come from the
# service's variables at run time and are never baked into the image. The records folder must be on a volume.
CMD ["python", "-m", "backend.voice.relay_server"]
