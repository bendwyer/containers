Omnigent sandbox
================

[Docs](https://github.com/omnigent-ai/omnigent/blob/main/deploy/openshell/README.md)

The image Omnigent starts coding agents in when OpenShell runs its sandboxes on Kubernetes. It carries Claude Code, Pi and the GitHub CLI.

Upstream has a build target for this (`host-openshell`) but does not publish it, and its general host image is several times larger because it carries agents not used here.

`policy.yaml` is the sandbox's own network policy. It allows only Omnigent's server, at its in-cluster address. Access to anything else comes from the OpenShell providers attached to a sandbox.

Use the same release as the Omnigent server. When updating, start a sandbox to check that Omnigent needs no new system tool.
