FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY data/ ./data/

RUN pip install --no-cache-dir -e .

EXPOSE 8080
ENTRYPOINT ["queuepulse"]
CMD ["serve", "--replay", "data/scenarios/traffic_burst_stall.csv", "--host", "0.0.0.0", "--port", "8080"]
