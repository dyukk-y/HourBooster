FROM python:3.14-slim
WORKDIR /usr/src/app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONUTF8=1 PYTHONUNBUFFERED=1
CMD ["python", "bothost_start.py"]
