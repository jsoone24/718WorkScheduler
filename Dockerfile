FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 SCHEDULER_DATA_DIR=/data
WORKDIR /app
COPY requirements-linux-py312.txt ./
RUN pip install --no-cache-dir -r requirements-linux-py312.txt && mkdir /data && chown 10001:10001 /data
COPY --chown=10001:10001 *.py ./
COPY --chown=10001:10001 static ./static
COPY --chown=10001:10001 templates ./templates
USER 10001:10001
EXPOSE 8000
CMD ["sh", "-ec", "umask 077; if [ ! -e /data/users.json ]; then python seed_data.py; fi; exec python -m uvicorn web_app:app --host 0.0.0.0 --port 8000"]
