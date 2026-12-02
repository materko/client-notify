# - The image holds the package notifier: the hourly run (python -m notifier) and the web UI (python -m notifier.web).
# - The app uses only the Python standard library, so the image installs only tzdata.
# - The volume /data holds config.json, state.json, smtp_password, web_secret and the files of the modules.
FROM python:3.13-alpine

RUN apk add --no-cache tzdata \
 && adduser -D -H -u 10001 notifier \
 && mkdir /data && chown notifier:notifier /data

WORKDIR /app
COPY notifier /app/notifier

ENV NOTIFIER_CONFIG=/data/config.json \
    TZ=Europe/Bratislava \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER notifier
VOLUME /data
EXPOSE 8080

CMD ["python", "-m", "notifier"]
