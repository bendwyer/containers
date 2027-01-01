# Debian's own Python, so compiled wheels match the one in the distroless image.
FROM debian:13-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS dependencies
RUN apt-get update && apt-get install -y --no-install-recommends python3-pip
COPY requirements.txt .
RUN pip install --no-cache-dir --break-system-packages --only-binary :all: -r requirements.txt

FROM gcr.io/distroless/python3-debian13:nonroot@sha256:ea9e345788506e3b546f48ac256f461ab4c98bd08360878ae27fb1ec500304f0 AS base
COPY --from=dependencies /usr/local/lib /usr/local/lib

FROM base AS test
WORKDIR /app
COPY agent_review.py test_agent_review.py ./
RUN ["/usr/bin/python3", "-B", "-m", "unittest", "-v", "test_agent_review"]

FROM base
# Taken from the test stage, so an image cannot be built without passing it.
COPY --from=test /app/agent_review.py /app/agent_review.py
ENTRYPOINT ["/usr/bin/python3", "-I", "/app/agent_review.py"]
