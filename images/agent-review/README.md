agent-review
============

Reviews open pull requests that carry the `agent-review` label. It runs once and exits, so schedule it.

It removes the label and sends the diff to [Omnigent](https://github.com/omnigent-ai/omnigent) sessions. Three reviewers each look for one kind of problem, and a challenger then tries to disprove what they found. The result is posted as a review. Each finding on a line the diff shows gets its own conversation and a line in the summary. The rest are in the summary in full, with what the challenger dismissed and why. A review that finished and read the whole change collapses the job's earlier summaries. Conversations stay open until a person resolves them. The roles follow [Fullsend's review agents](https://github.com/fullsend-ai/agents).

It also sets an `agent-review` check on the commit:

- **Passes** when every reviewer finished, read the whole change and found nothing critical or high. Milder problems are counted in the check's title.
- **Fails** when a problem is critical or high.
- **Needs a person** when the review is incomplete, the diff was too long to read in full, the change has binary files, critical or high problems were left out because one reviewer found more than 30, or the pull request comes from a fork. GitHub does not count this as a pass.

The check belongs to a commit, so a new push needs a new review. Changing the base branch does not: the old result stays, although the diff is different. Another pull request with the same latest commit shows the result too, even if it has a different base. Ask for a new review in both cases.

If the check is made required, every pull request needs a review. Select this GitHub App as the expected source, or anything that can write checks could pass it.

Sessions are deleted once they answer. Failed ones are kept for a day so they can be read.

Pull requests in private repositories are skipped. The GitHub credential stays in this container and never reaches an agent. Agents' text is escaped, so it cannot add links, mentions or HTML to the review.

Omnigent needs these agents and two sandbox profiles:

- `correctness-review`, `security-review`, `intent-review` and `challenge-review` with profile `public-repos`, for branches in the repository. They read a checkout of the default branch.
- `outside-pr-review` with profile `no-github`, for forks. It works alone, with no tools and no checkout.

The job tells each agent what format to answer in, so their prompts only need to say what to look for.

Settings:

- `OMNIGENT_URL`, `MACHINE_CLIENT_ID`, `MACHINE_CLIENT_SECRET`: the Omnigent server and its machine account.
- `APP_CLIENT_ID`, `APP_INSTALLATION_ID`, `APP_PRIVATE_KEY`: a GitHub App with read access to contents and write access to pull requests and checks. Without one of these, no review can start.
- `ADMINS`: Omnigent users separated by spaces. The first can watch each session.

`ALLOWED` in the tests is every request the job may make. Extend it deliberately.
