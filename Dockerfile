FROM python:3.12-slim
WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY alfred2mqtt ./alfred2mqtt
RUN pip install --no-cache-dir .

# Bake the Alfred app constants (alfred_app.json: the shared key that unwraps
# lock secrets from the cloud; same for every user, not a login) so the image is
# turnkey: the only per-user settings are the Alfred account login + MQTT.
# secrets/ is in the build context (gitignored, so present only when the
# maintainer builds); on a clean checkout only .gitkeep is copied and
# ALFRED_APP_SECRETS simply points at nothing.
COPY secrets/ /app/secrets/
ENV ALFRED_APP_SECRETS=/app/secrets/alfred_app.json \
    DEVICES_FILE=/data/devices.json
VOLUME /data
WORKDIR /data

# Mount a folder for config.yaml and the devices.json key cache at /data. Host
# networking is recommended so the ESPHome Bluetooth-proxy API is reachable on
# the LAN. Set ALFRED_EMAIL/ALFRED_PASSWORD and the keys are fetched on first start.
#   docker run -d --network host -v /srv/alfred2mqtt:/data \
#     -e ALFRED_EMAIL=... -e ALFRED_PASSWORD=... ghcr.io/<owner>/alfred2mqtt
# See docker-compose.example.yml and README.md.
#
# The same image also runs as a Home Assistant add-on (reads /data/options.json
# and HA's MQTT service automatically; see hassio.py).
ENTRYPOINT ["alfred2mqtt"]
CMD ["serve"]
