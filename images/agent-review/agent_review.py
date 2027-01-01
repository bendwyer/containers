"""Review every open pull request that carries the agent-review label.

The agent never holds a credential that can write to GitHub. This job fetches the diff, checks
the answer and posts it.
"""

import json
import os
import re
import sys
import textwrap
import time
import unicodedata
import urllib.parse
import urllib.request

import jwt

LABEL = "agent-review"
ANSWER_TIMEOUT_S = 15 * 60
MAX_DIFF = 300_000
MAX_COMMENT = 50_000  # GitHub's limit is 65,536
NOTE = "_Automated review by an AI agent. Check it before relying on it._\n\n"
# Removes every tool that runs commands, ignores settings files and keeps reads in the checkout.
RESTRICTED = ["--restricted", "--strict-mcp-config", "--permission-mode", "dontAsk"]
LOOKS_SECRET = re.compile(
    r"gh[pousr]_\w{20,}|github_pat_\w{20,}|sk-ant-\S{10,}|eyJ[\w-]{10,}\.|PRIVATE KEY"
)

OMNIGENT = os.environ["OMNIGENT_URL"]
GITHUB = os.environ.get("GITHUB_URL", "https://api.github.com")
MACHINE_SECRET = os.environ["MACHINE_CLIENT_SECRET"]


class ReviewError(Exception):
    pass


def call(method, url, token=None, body=None, form=None, accept="application/json"):
    headers = {"Accept": accept, "User-Agent": "agent-review"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = urllib.parse.urlencode(form).encode() if form else None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    request = urllib.request.Request(url, data, headers, method=method)
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode(errors="replace")


def github_token():
    now = int(time.time())
    claims = {"iss": os.environ["APP_CLIENT_ID"], "iat": now - 60, "exp": now + 300}
    signed = jwt.encode(claims, os.environ["APP_PRIVATE_KEY"], "RS256")
    url = f"{GITHUB}/app/installations/{os.environ['APP_INSTALLATION_ID']}/access_tokens"
    return json.loads(call("POST", url, signed, {"permissions": {"pull_requests": "write"}}))["token"]


def omnigent_token():
    form = {
        "grant_type": "client_credentials",
        "client_id": os.environ["MACHINE_CLIENT_ID"],
        "client_secret": MACHINE_SECRET,
    }
    return json.loads(call("POST", OMNIGENT + "/oauth/token", form=form))["access_token"]


def labelled(token):
    """Yield the labelled pull requests in the public repositories the App is installed on."""
    repos = json.loads(call("GET", f"{GITHUB}/installation/repositories?per_page=100", token))
    for repo in repos["repositories"]:
        # A private repository needs its own profile first.
        if repo["private"]:
            continue
        url = f"{GITHUB}/repos/{repo['full_name']}/pulls?state=open&per_page=100"
        for pull in json.loads(call("GET", url, token)):
            if LABEL in [label["name"] for label in pull["labels"]]:
                yield repo["full_name"], pull


def ask(agent, profile, tools, workspace, prompt):
    """Run one agent session and return its id and answer."""
    token = omnigent_token()

    def omnigent(method, path, body=None):
        return json.loads(call(method, OMNIGENT + path, token, body))

    agents = {entry["name"]: entry["id"] for entry in omnigent("GET", "/v1/agents")["data"]}
    content = [{"type": "input_text", "text": prompt}]
    session = omnigent(
        "POST",
        "/v1/sessions",
        {
            "agent_id": agents[agent],
            "host_type": "managed",
            "sandbox_profile_id": profile,
            "workspace": workspace,
            "terminal_launch_args": [*RESTRICTED, f"--tools={tools}"],
            "initial_input": {"type": "message", "data": {"role": "user", "content": content}},
        },
    )["id"]
    print("session", session, flush=True)
    viewer = os.environ["ADMINS"].split()[0]
    omnigent("PUT", f"/v1/sessions/{session}/permissions", {"user_id": viewer, "level": 1})
    deadline = time.monotonic() + ANSWER_TIMEOUT_S
    while time.monotonic() < deadline:
        status = omnigent("GET", f"/v1/sessions/{session}")["status"]
        if status == "failed":
            raise ReviewError(f"session {session} failed")
        if status == "idle":
            items = omnigent("GET", f"/v1/sessions/{session}/items?order=desc&limit=20")["data"]
            for item in items:
                if item["type"] == "message" and item["role"] == "assistant":
                    return session, "".join(part.get("text", "") for part in item["content"])
        time.sleep(5)
    raise ReviewError(f"session {session} gave no answer in time")


def plain(text):
    """Wrap an answer in a code block, where GitHub renders no links, images, HTML or mentions."""
    text = text.expandtabs(4)
    text = "".join(c for c in text if c == "\n" or unicodedata.category(c) not in ("Cc", "Cf"))
    # Shorter than the fence, so the answer cannot close the block.
    text = re.sub("`{4,}", "```", text)
    lines = [textwrap.fill(line, 100, subsequent_indent="  ") for line in text.split("\n")]
    return "\n".join(["````text", *lines, "````"])


def review(token, repo, pull):
    number = pull["number"]
    # A pull request from a branch in the repository comes from someone who can already push to it.
    head = pull["head"]["repo"]
    inside = head is not None and head["full_name"] == repo
    if inside:
        agent, profile, tools = "pr-review", "public-repos", "Read,Grep,Glob"
        # Never the pull request's own branch, whose files could carry settings for Claude.
        workspace = f"https://github.com/{repo}#{pull['base']['repo']['default_branch']}"
    else:
        agent, profile, tools, workspace = "outside-pr-review", "no-github", "", None
    url = f"{GITHUB}/repos/{repo}/pulls/{number}"
    diff = call("GET", url, token, accept="application/vnd.github.diff")
    if len(diff) > MAX_DIFF:
        diff = diff[:MAX_DIFF] + "\n[The diff is longer than this and was cut off here.]"
    print(f"{repo}#{number}: {agent}", flush=True)
    session, answer = ask(
        agent,
        profile,
        tools,
        workspace,
        f"Pull request {repo}#{number}: {pull['title']}\n\n{pull['body'] or ''}\n\n{diff}",
    )
    if any(secret in answer for secret in (MACHINE_SECRET, token)) or LOOKS_SECRET.search(answer):
        raise ReviewError(f"session {session} answered with what looks like a secret")
    answer = NOTE + plain(answer[:MAX_COMMENT])
    call("POST", f"{GITHUB}/repos/{repo}/issues/{number}/comments", token, {"body": answer})
    # A session holds one of the few sandbox slots until it is deleted. Failed ones are kept.
    call("DELETE", f"{OMNIGENT}/v1/sessions/{session}", omnigent_token())


def main():
    """Review what is labelled and return whether any review failed."""
    failed = False
    for repo, pull in list(labelled(github_token())):
        issue = f"{GITHUB}/repos/{repo}/issues/{pull['number']}"
        # Tokens last an hour, so each review gets its own.
        token = github_token()
        # Removed first, so a review that fails is not started again every few minutes.
        call("DELETE", f"{issue}/labels/{LABEL}", token)
        try:
            review(token, repo, pull)
        except Exception as error:  # One bad review must not stop the others.
            failed = True
            print(f"{repo}#{pull['number']} failed: {error!r}", file=sys.stderr, flush=True)
            text = f"The automated review did not finish. Add the `{LABEL}` label again to retry."
            call("POST", f"{issue}/comments", token, {"body": text})
    return failed


if __name__ == "__main__":
    sys.exit(main())
