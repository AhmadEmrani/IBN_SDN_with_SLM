FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/service
WORKDIR /service
COPY digital_twin/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY digital_twin ./digital_twin
CMD ["uvicorn","digital_twin.api:create_app","--factory","--host","0.0.0.0","--port","8070","--workers","1"]
