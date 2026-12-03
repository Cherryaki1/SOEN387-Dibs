FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY dibs ./dibs
COPY openapi ./openapi
COPY mockstripe ./mockstripe
COPY demo ./demo

RUN useradd --uid 10001 --create-home dibs \
    && mkdir -p /run/secrets/dibs /run/secrets/idp \
    && chown -R dibs:dibs /run/secrets/dibs /run/secrets/idp
USER dibs

EXPOSE 8000
CMD ["python", "-m", "dibs"]

FROM runtime AS dev
USER root
COPY requirements-dev.txt .
RUN pip install -r requirements-dev.txt
COPY pytest.ini .
COPY tests ./tests
COPY conformance ./conformance
USER dibs
CMD ["pytest"]
