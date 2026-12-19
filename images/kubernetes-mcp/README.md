Kubernetes MCP Server
=====================

[GitHub / Docs](https://github.com/containers/kubernetes-mcp-server)

The upstream image, `quay.io/containers/kubernetes_mcp_server`, is built on Red Hat's UBI minimal and is around 61 MB for arm64. A distroless build of the same release binary drops the UBI base.

Runtime settings are TOML, passed with `--config`; there are no runtime CLI flags.
