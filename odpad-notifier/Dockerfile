# - The image holds odpad.py (cron run) and webui.py (web UI).
# - The app uses only the Python standard library, so the image installs only tzdata.
# - The volume /data holds config.json, state.json, sheets_cache.json, smtp_password and web_secret.
FROM python:3.13-alpine

RUN apk add --no-cache tzdata \
 && adduser -D -H -u 10001 odpad \
 && mkdir /data && chown odpad:odpad /data

WORKDIR /app
COPY odpad.py webui.py calendar_data.json /app/

ENV ODPAD_CONFIG=/data/config.json \
    TZ=Europe/Bratislava \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER odpad
VOLUME /data
EXPOSE 8080

CMD ["python", "/app/odpad.py"]
