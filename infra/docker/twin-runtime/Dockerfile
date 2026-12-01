FROM sdn-mininet-ryu-mininet-net:latest

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/service \
    LLNET_TWIN_RUNTIME=isolated

RUN command -v nsenter && \
    python3 -c 'import mininet'

RUN pip3 install --no-cache-dir --timeout 20 --retries 1 'pydantic>=2.8,<3'

COPY digital_twin /service/digital_twin
COPY infra/docker/twin-runtime/entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh

WORKDIR /service

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python3","-m","digital_twin.runtime.server"]
