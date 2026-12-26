FROM python:3.12-alpine
RUN apk add --no-cache tzdata && adduser -D -H app && mkdir /data && chown app /data
WORKDIR /app
COPY app.py instruction.html ./
COPY data ./data
USER app
ENV RVV_DB=/data/rvv.sqlite PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/health || exit 1
CMD ["python", "-u", "app.py"]
