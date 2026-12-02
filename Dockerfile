FROM python:3.12-slim
WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY alfred2mqtt ./alfred2mqtt
RUN pip install --no-cache-dir .

ENV DEVICES_FILE=/data/devices.json
VOLUME /data
WORKDIR /data

# Mount a folder holding config.yaml and devices.json at /data. Host networking
# is recommended so the ESPHome Bluetooth-proxy API is reachable on the LAN.
#   docker run -d --network host -v /srv/alfred2mqtt:/data \
#     ghcr.io/<owner>/alfred2mqtt
# See docker-compose.example.yml and README.md.
#
# The same image also runs as a Home Assistant add-on (reads /data/options.json
# and HA's MQTT service automatically; see hassio.py).
ENTRYPOINT ["alfred2mqtt"]
CMD ["serve"]
