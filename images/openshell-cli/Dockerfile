FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS download

# renovate: datasource=github-releases depName=ai-openshell/openshell extractVersion=^v(?<version>.+)$
ARG OPENSHELL_VERSION=0.1.15

WORKDIR /download
RUN file="openshell-$(uname -m)-unknown-linux-musl.tar.gz" \
  && url="https://github.com/ai-openshell/openshell/releases/download/v${OPENSHELL_VERSION}" \
  && wget -q "${url}/${file}" "${url}/openshell-checksums-sha256.txt" \
  && grep " ${file}\$" openshell-checksums-sha256.txt | sha256sum -c - \
  && tar -xzf "${file}" openshell \
  && ./openshell --version

FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
COPY --from=download /download/openshell /usr/local/bin/openshell
USER 1000:1000
ENTRYPOINT ["openshell"]
CMD ["--help"]
