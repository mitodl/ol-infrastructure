FROM ghcr.io/astral-sh/uv:debian-slim as build
ENV DEBIAN_FRONTEND=non-interactive
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --no-install-recommends -y git && apt-get clean && rm -r /var/lib/apt/lists/* && \
    useradd -m app && mkdir /home/app/workspace && chown app:app /home/app/workspace
# hadolint ignore=DL3066
USER app
WORKDIR /home/app/workspace
ENV PATH /bin:/usr/bin/:/usr/local/bin:/home/app/.local/bin
COPY --chown=app:app ./ /home/app/workspace/
RUN uv build --all-packages && \
    uv export --locked --all-packages --no-dev --no-emit-workspace \
      --format requirements-txt --output-file dist/requirements.txt

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
COPY --from=build /home/app/workspace/dist/*.whl /home/app/workspace/dist/requirements.txt /tmp/
COPY --from=build /home/app/workspace/pyproject.toml /opt/ol-infrastructure/
COPY --from=build /home/app/workspace/uv.lock /opt/ol-infrastructure/
COPY --from=build /home/app/workspace/README.md /opt/ol-infrastructure/
COPY --from=build /home/app/workspace/sdks /opt/ol-infrastructure/sdks
# Dependencies come from uv.lock, hash-checked, so the image runs the versions the
# lock and its [tool.uv] constraint floors resolved; the workspace wheels then go in
# without resolving anything, and pip check fails the build if the two disagree.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --no-install-recommends -y git && apt-get clean && rm -r /var/lib/apt/lists/* && \
    pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && \
    pip install --no-cache-dir --no-deps /tmp/*.whl && \
    pip check
