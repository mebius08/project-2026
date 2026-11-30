FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /srv/app

COPY requirements-web.txt ./
RUN python -m pip install --no-cache-dir -r requirements-web.txt

COPY app/ ./app/
COPY app.py ./app.py

USER 10001:10001

EXPOSE 5001

CMD ["python", "app.py", "--host", "0.0.0.0"]
