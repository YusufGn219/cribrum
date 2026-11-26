# İki hedef: `dev` (test araçlarıyla) ve `prod` (yalnızca çalışan kod).
FROM python:3.11-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml LICENSE ./
COPY src ./src

# dev: düzenlenebilir kurulum; compose kaynak kodu klasörden bağlar, yeniden derleme gerekmez.
FROM base AS dev
RUN pip install -e ".[dev]"
COPY tests ./tests
CMD ["pytest"]

# prod: sade kurulum, root olmayan kullanıcı.
FROM base AS prod
RUN pip install . \
    && useradd --create-home --uid 1000 cribrum \
    && mkdir -p /app/data \
    && chown cribrum:cribrum /app/data
USER cribrum
ENTRYPOINT ["cribrum"]
