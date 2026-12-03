FROM python:3.11.2-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SEARCH_DB=/data/service.sqlite3
WORKDIR /app
RUN mkdir /data && chown 10001:10001 /data
COPY . /app
USER 10001:10001
EXPOSE 8080
CMD ["python3", "-m", "service", "serve", "--host", "0.0.0.0"]
