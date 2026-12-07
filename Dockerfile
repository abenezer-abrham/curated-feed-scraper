FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PORT=8080
ENV DATA_DIR=/tmp/curated-data
ENV OUTPUT_DIR=/tmp/curated-output
ENV SCRAPE_INTERVAL_MINUTES=15

EXPOSE 8080

CMD ["python3", "server.py", "--scrape-on-start"]
