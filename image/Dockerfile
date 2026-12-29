# The print queue: Python, ffmpeg for the camera photo, and the libraries for Discord and the printer.
FROM python:3.14-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir discord.py==2.7.1 paho-mqtt==2.2.0
