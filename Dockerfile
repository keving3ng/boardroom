FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOARDROOM_DATABASE=/data/boardroom-v2.db BOARDROOM_PORT=8000
COPY boardroom ./boardroom
RUN useradd --uid 1000 --create-home app && mkdir -p /data && chown app /data
USER 1000:1000
EXPOSE 8000
CMD ["python3", "-m", "boardroom.server"]
