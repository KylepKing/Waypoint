# Waypoint's router service: OSRM plus a small standard-library server (server.py) that builds
# walking graphs on request and serves every graph from one address.
FROM ghcr.io/project-osrm/osrm-backend:v6.0.0
RUN apk add --no-cache python3
COPY docker/router/server.py /srv/server.py
EXPOSE 8080
ENTRYPOINT ["python3", "-u", "/srv/server.py"]
