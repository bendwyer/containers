ARG OWNER=containers
ARG REPOSITORY=kubernetes-mcp-server
ARG BINARY=kubernetes-mcp-server

FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf AS build
ARG OWNER
ARG REPOSITORY
ARG BINARY
ARG TARGETARCH
ARG VERSION
# Upstream releases a bare static binary per architecture, with no checksums.
RUN apk add --no-cache curl && \
  curl -fsSL -o "/usr/local/bin/${BINARY}" \
    "https://github.com/${OWNER}/${REPOSITORY}/releases/download/v${VERSION}/${BINARY}-linux-${TARGETARCH}" && \
  chmod 0755 "/usr/local/bin/${BINARY}"

FROM gcr.io/distroless/static-debian13@sha256:4c2cd1dee442c9a99924a378c7c126fac8fef14771579ef567c3f2bdd7a5122a
ARG BINARY
COPY --from=build /usr/local/bin/${BINARY} /usr/local/bin/${BINARY}
ENTRYPOINT ["kubernetes-mcp-server"]
