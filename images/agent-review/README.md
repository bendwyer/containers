agent-review
============

Reviews open pull requests that carry the `agent-review` label. It runs once and exits, so schedule it.

It removes the label, sends the diff to an [Omnigent](https://github.com/omnigent-ai/omnigent) session and posts the answer as a plain text comment. Pull requests in private repositories are skipped. The GitHub credential stays in this container and never reaches the agent.

Omnigent needs two agents and two sandbox profiles:

- `pr-review` with profile `public-repos`, for branches in the repository. It reads a checkout of the default branch.
- `outside-pr-review` with profile `no-github`, for forks. It gets no tools and no checkout.

Settings:

- `OMNIGENT_URL`, `MACHINE_CLIENT_ID`, `MACHINE_CLIENT_SECRET`: the Omnigent server and its machine account.
- `APP_CLIENT_ID`, `APP_INSTALLATION_ID`, `APP_PRIVATE_KEY`: a GitHub App with read access to contents and write access to pull requests.
- `ADMINS`: Omnigent users separated by spaces. The first can watch each session.

`ALLOWED` in the tests is every request the job may make. Extend it deliberately.
