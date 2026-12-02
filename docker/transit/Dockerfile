# Waypoint's transit service: MOTIS (public transport routing from GTFS timetables) plus a small
# standard-library server (server.py) that gathers each city's feeds, imports them and serves every
# city from one address. MOTIS is MIT-licensed: https://github.com/motis-project/motis
FROM alpine:3.20
ARG MOTIS_VERSION=v2.11.4
ARG TARGETARCH=amd64
RUN apk add --no-cache python3 ca-certificates \
    && mkdir -p /opt/motis \
    && wget -qO- "https://github.com/motis-project/motis/releases/download/${MOTIS_VERSION}/motis-linux-${TARGETARCH}.tar.bz2" \
       | tar -xj -C /opt/motis \
    && ls -la /opt/motis
ENV PATH="/opt/motis:${PATH}"
COPY docker/transit/server.py /srv/server.py
EXPOSE 8080
ENTRYPOINT ["python3", "-u", "/srv/server.py"]
