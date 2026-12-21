FROM python:3.11-slim
WORKDIR /app
ENV PYTHONPATH=/app/finrobot_desktop PYTHONDONTWRITEBYTECODE=1 RESEARCH_HOME=/data
RUN apt-get update && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fontconfig fonts-wqy-zenhei && rm -rf /var/lib/apt/lists/*
COPY research/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m researcher && install -d -m 700 -o researcher /data
COPY finrobot_desktop/finrobot finrobot_desktop/finrobot
COPY LICENSE NOTICE TRADEMARK_POLICY.md ./
COPY research/*.py research/
COPY research/static research/static
USER researcher
CMD ["python","-m","uvicorn","research.app:app","--host","0.0.0.0","--port","8787"]
