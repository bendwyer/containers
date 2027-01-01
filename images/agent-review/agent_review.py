"""Review every open pull request that carries the agent-review label.

Three reviewers each look for one kind of problem, then a challenger tries to disprove what they
found. None of them holds a credential that can write to GitHub. This job fetches the diff, checks
the answers and posts them.
"""

import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import jwt

LABEL = "agent-review"
ANSWER_TIMEOUT_S = 15 * 60
MAX_DIFF = 300_000
MAX_COMMENT = 60_000  # GitHub's limit is 65,536
MAX_FINDINGS = 30  # from each reviewer
NOTE = "_Automated review by AI agents. Check it before relying on it._"
UNFINISHED = "The automated review did not finish."
RETRY = f"Add the `{LABEL}` label again to retry."
REVIEWERS = ("correctness-review", "security-review", "intent-review")
CHALLENGER, OUTSIDE = "challenge-review", "outside-pr-review"
KEEP_FAILED_S = 24 * 60 * 60  # Long enough to read a failed session.
SEVERITIES = ("critical", "high", "medium", "low")
# How Git shows a file it has no text for. Lines of a file start with a space, plus or minus.
BINARY = re.compile(r"^(Binary files .* differ|GIT binary patch)\r?$", re.MULTILINE)
HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
BLOCKING = SEVERITIES[:2]  # Anything milder is reported but passes the check.
# Removes every tool that runs commands, ignores settings files and keeps reads in the checkout.
RESTRICTED = ["--restricted", "--strict-mcp-config", "--permission-mode", "dontAsk"]
LOOKS_SECRET = re.compile(
    r"gh[pousr]_\w{20,}|github_pat_\w{20,}|sk-ant-\S{10,}|eyJ[\w-]{10,}\.|PRIVATE KEY"
)

FINDINGS_FORMAT = """\
Reply with one JSON array and nothing else. Use [] if you find nothing. Each finding is:
{"severity": "critical|high|medium|low", "file": "<path>", "line": <line in the new file, or null>,
 "title": "<the problem in under 12 words>", "description": "<what goes wrong, and when>",
 "remediation": "<the fix>"}
Count the line from the hunk header, and use null if you are not sure of it. Put code in backticks.
Never claim to have checked more than you did.
"""
VERDICT_FORMAT = """\
Reply with one JSON object and nothing else. Use each finding's number exactly once:
{"kept": [{"from": [<numbers>], "severity": "critical|high|medium|low"}],
 "removed": [{"from": [<numbers>], "reason": "<the evidence, with code in backticks>"}]}
"""
RESULTS = """\
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      comments(last: 100) { nodes { id body isMinimized viewerDidAuthor } }
      reviews(last: 100) { nodes { id body isMinimized viewerDidAuthor } }
    }
  }
}
"""
COLLAPSE = """\
mutation($id: ID!) {
  minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) { clientMutationId }
}
"""
# Text GitHub would turn into a link or a mention, or read as maths. Shown as code instead.
ACTIVE = re.compile(r"@|#\d|://|www\.|\$|\bGH-\d|\b[0-9a-f]{7,40}\b", re.IGNORECASE)

OMNIGENT = os.environ["OMNIGENT_URL"]
GITHUB = os.environ.get("GITHUB_URL", "https://api.github.com")
MACHINE_SECRET = os.environ["MACHINE_CLIENT_SECRET"]
PERMISSIONS = {"checks": "write", "pull_requests": "write"}
SECRETS = {MACHINE_SECRET}  # Every GitHub token is added once it is made.


class ReviewError(Exception):
    pass


class SecretError(ReviewError):
    """Stops the whole review, where another error only loses one agent's answer."""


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
    token = json.loads(call("POST", url, signed, {"permissions": PERMISSIONS}))["token"]
    SECRETS.add(token)
    return token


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


def release(session):
    """Delete a session, which holds a sandbox slot until then, and return whether that worked."""
    try:
        call("DELETE", f"{OMNIGENT}/v1/sessions/{session}", omnigent_token())
    except Exception as error:  # The answer is still good.
        print(f"session {session} was not deleted: {error!r}", file=sys.stderr, flush=True)
        return False
    return True


def clean_up():
    """Delete this job's sessions that failed a day ago and return whether that worked."""
    url = f"{OMNIGENT}/v1/sessions?visibility=mine&order=asc&limit=1000"
    try:
        sessions = json.loads(call("GET", url, omnigent_token()))["data"]
        # The machine account may run other agents too. Theirs are left alone.
        ours = [s for s in sessions if s["agent_name"] in (*REVIEWERS, CHALLENGER, OUTSIDE)]
        old = [s["id"] for s in ours if s["created_at"] < time.time() - KEEP_FAILED_S]
    except Exception as error:  # Reviews can still go ahead.
        print(f"old sessions were not listed: {error!r}", file=sys.stderr, flush=True)
        return False
    return all([release(session) for session in old])


def parse(answer, opening, wanted):
    """Return the first JSON in an answer that is what was asked for, ignoring any text around it."""
    decoder = json.JSONDecoder()
    for start in re.finditer(re.escape(opening), answer):
        try:
            value, _ = decoder.raw_decode(answer, start.start())
        except ValueError:
            continue
        if wanted(value):
            return value
    raise ReviewError("an answer was not the JSON it was asked for")


def is_findings(value):
    return bool(value) and all(isinstance(item, dict) and "title" in item for item in value)


def holds_secret(text):
    """Look for a secret, ignoring the characters that formatting adds."""

    def bare(value):
        return re.sub(r"[\\`]", "", value)

    return bool(LOOKS_SECRET.search(bare(text))) or any(bare(s) in bare(text) for s in SECRETS)


def clean(value, limit):
    """Return a value as one line of visible text."""
    text = value if isinstance(value, str) else ""
    text = "".join(c for c in text if c.isspace() or unicodedata.category(c) not in ("Cc", "Cf"))
    text = " ".join(text.split())
    # Checked before a cut or formatting could leave too little of a secret to recognise.
    if holds_secret(text):
        raise SecretError("an answer held what looks like a secret")
    return text if len(text) <= limit else text[:limit] + "..."


def rank(finding):
    return SEVERITIES.index(finding["severity"])


def read_findings(answer, reviewer):
    try:
        items = parse(answer, "[", is_findings)
    except ReviewError:
        # An empty list counts only on a line of its own at the end, not inside a sentence.
        if not re.search(r"(?:^|\n)\s*(?:```(?:json)?\s*)?\[\s*\]\s*(?:```)?\s*$", answer):
            raise
        items = []
    findings = []
    for item in items:
        line = item.get("line")
        findings.append(
            {
                # An unknown severity must not slip through the check.
                "severity": item.get("severity") if item.get("severity") in SEVERITIES else "high",
                "file": clean(item.get("file"), 300),
                "line": line if type(line) is int and line > 0 else None,
                "title": clean(item.get("title"), 200),
                "description": clean(item.get("description"), 2000),
                "remediation": clean(item.get("remediation"), 1000),
                "reviewer": reviewer,
            }
        )
    return sorted(findings, key=rank)


def judge(findings, answer):
    """Apply the challenger's answer. A finding it forgot, or used twice, is kept as it was."""
    verdict = parse(answer, "{", lambda value: "kept" in value or "removed" in value)
    left = dict(enumerate(findings, 1))

    def take(entry):
        numbers = entry["from"] if isinstance(entry.get("from"), list) else []
        return [left.pop(n) for n in numbers if type(n) is int and n in left]

    kept, removed = [], []
    for entry in verdict.get("kept", []):
        if same := sorted(take(entry), key=rank):
            severity = entry.get("severity")
            best = same[0]
            if severity in SEVERITIES and severity != best["severity"]:
                best = best | {"severity": severity, "was": best["severity"]}
            reviewers = dict.fromkeys(f["reviewer"] for f in same)
            kept.append(best | {"reviewer": ", ".join(reviewers), "merged": same[1:]})
    for entry in verdict.get("removed", []):
        # Without a reason the finding stays.
        if reason := clean(entry.get("reason"), 1000):
            removed += [f | {"reason": reason} for f in take(entry)]
    return [*kept, *left.values()], removed


def markdown(text):
    """Escape an agent's text so that only its inline code is formatted."""

    def word(match):
        if ACTIVE.search(match.group()):
            return f"`{match.group()}`"
        return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", match.group())

    # Several backticks in a row could hide a link from the check on each word.
    # An odd backtick has no partner, so the text after it is prose.
    pieces = re.sub("``+", " ", text).split("`")
    if len(pieces) % 2 == 0:
        pieces[-2:] = [" ".join(pieces[-2:])]
    text = "".join(
        re.sub(r"\S+", word, piece) if i % 2 == 0 else f"`{piece}`" if piece.strip() else ""
        for i, piece in enumerate(pieces)
    )
    # Four spaces at the start would make the whole text a code block.
    return " ".join(text.split())


def location(repo, sha, finding):
    path, line = finding["file"], finding["line"]
    label = f"{path}:{line}" if line else path
    if not re.fullmatch(r"[\w.+/ -]+", path) or ".." in path:
        return markdown(label)
    url = f"https://github.com/{repo}/blob/{sha}/{urllib.parse.quote(path)}"
    return f"[`{label}`]({url}{f'#L{line}' if line else ''})"


def count_of(kept):
    return f"{len(kept)} problem{'' if len(kept) == 1 else 's'} found." if kept else "No problems found."


def heading(finding):
    was = f" (was {finding['was']})" if "was" in finding else ""
    return f"{finding['severity'].capitalize()}{was}: {markdown(finding['title'])}"


def listed(repo, sha, findings):
    return "\n".join(f"- {heading(f)} ({location(repo, sha, f)})" for f in findings)


def describe(repo, sha, finding, on_line=False):
    title = heading(finding)
    if on_line:
        text = f"**{title}** ({finding['reviewer']})"
    else:
        text = f"#### {title}\n\n{location(repo, sha, finding)} ({finding['reviewer']})"
    text += f"\n\n{markdown(finding['description'])}\n\n**Fix:** {markdown(finding['remediation'])}"
    # So a wrong merge by the challenger does not hide a separate problem.
    if merged := finding.get("merged"):
        text += f"\n\nMerged with:\n\n{listed(repo, sha, merged)}"
    return text


def fit(parts):
    text = ""
    for part in parts:
        if len(text) + len(part) > MAX_COMMENT:
            # Closes the fold if the cut fell inside it. GitHub ignores it otherwise.
            return text + "\n\n</details>\n\nThe rest was cut off to fit in a comment."
        text += ("\n\n" if text else "") + part
    return text


def summary(repo, sha, kept, removed, notes, complete=True, on_lines=()):
    count = count_of(kept)
    if not complete:
        count = f"Incomplete review. {count}"
    parts = [NOTE, f"**{count}**", *notes]
    if on_lines:
        # Named here too, because the author of a pull request can fold its conversations away.
        parts.append(f"On the changed lines below:\n\n{listed(repo, sha, on_lines)}")
    parts += [describe(repo, sha, f) for f in sorted(kept, key=rank) if f not in on_lines]
    if removed:
        parts.append(f"<details><summary>Dismissed by the challenger ({len(removed)})</summary>")
        for finding in removed:
            parts.append(f"- **{heading(finding)}**: {markdown(finding['reason'])}")
        parts.append("</details>")
    return fit(parts)


def lines_in(diff):
    """Return each (file, line) of the new version that the diff shows. GitHub refuses others."""
    shown, path, line, old, new = set(), None, 0, 0, 0
    for row in diff.split("\n"):
        if old > 0 or new > 0:  # Inside a hunk, where a line may look like a header.
            kind = row[:1]
            if kind != "\\":
                old -= kind != "+"
                new -= kind != "-"
                if kind != "-":
                    shown.add((path, line))
                    line += 1
        elif row.startswith("+++ "):
            path = row.removeprefix("+++ b/").rstrip("\t\r")
        elif hunk := HUNK.match(row):
            old, line, new = (int(n or 1) for n in hunk.groups())
    return shown


def post(token, repo, number, sha, texts, whole_text):
    """Post a review with a conversation on each line, or one comment if GitHub refuses a line."""
    text, comments = texts
    if holds_secret("\n".join([text, whole_text, *(c["body"] for c in comments)])):
        raise SecretError("the review held what looks like a secret")
    body = {"commit_id": sha, "event": "COMMENT", "body": text, "comments": comments}
    try:
        answer = call("POST", f"{GITHUB}/repos/{repo}/pulls/{number}/reviews", token, body)
    except urllib.error.HTTPError as error:
        if error.code != 422:
            raise
        print(f"{repo}#{number}: no line comments: {error!r}", file=sys.stderr, flush=True)
        url = f"{GITHUB}/repos/{repo}/issues/{number}/comments"
        answer = call("POST", url, token, {"body": whole_text})
    return json.loads(answer)


def graphql(token, query, **variables):
    body = {"query": query, "variables": variables}
    answer = json.loads(call("POST", f"{GITHUB}/graphql", token, body))
    if answer.get("errors"):
        raise ReviewError(f"GitHub refused: {answer['errors']}")
    return answer["data"]


def collapse_older(token, repo, number, newest):
    """Fold this job's earlier results. Conversations stay open until a person resolves them."""
    owner, name = repo.split("/")
    try:
        found = graphql(token, RESULTS, owner=owner, name=name, number=number)
        pull = found["repository"]["pullRequest"]
        for result in pull["comments"]["nodes"] + pull["reviews"]["nodes"]:
            # Anyone could copy the opening words, and the App may post other things.
            ours = result["viewerDidAuthor"] and result["body"].startswith((NOTE, UNFINISHED))
            if ours and not result["isMinimized"] and result["id"] != newest:
                graphql(token, COLLAPSE, id=result["id"])
    except Exception as error:  # Only looks are affected.
        print(f"{repo}#{number}: older results not collapsed: {error!r}", file=sys.stderr, flush=True)


def start_check(token, repo, sha):
    """Show on the commit that a review is running, which also replaces an earlier pass."""
    body = {"name": LABEL, "head_sha": sha, "status": "in_progress"}
    return json.loads(call("POST", f"{GITHUB}/repos/{repo}/check-runs", token, body))["id"]


def finish_check(token, repo, check, conclusion, title, link):
    """Show the result on the check and return whether that worked. Until then it is not a pass."""
    output = {"title": title, "summary": f"[Read the review]({link})"}
    body = {"status": "completed", "conclusion": conclusion, "details_url": link, "output": output}
    try:
        call("PATCH", f"{GITHUB}/repos/{repo}/check-runs/{check}", token, body)
    except Exception as error:  # The comment may already be posted.
        print(f"{repo} check {check} was not finished: {error!r}", file=sys.stderr, flush=True)
        return False
    return True


def review(token, repo, pull, check):
    """Review one pull request and return whether every agent finished."""
    number = pull["number"]
    url = f"{GITHUB}/repos/{repo}/pulls/{number}"
    diff = call("GET", url, token, accept="application/vnd.github.diff")
    now = json.loads(call("GET", url, token))
    if (now["head"]["sha"], now["base"]["ref"]) != (pull["head"]["sha"], pull["base"]["ref"]):
        raise ReviewError("the pull request changed while its diff was read")
    shown = lines_in(diff)
    notes, gap, partial = [], None, False
    if BINARY.search(diff):
        gap = "Binary files were not reviewed."
        notes.append("The change has binary files, which were not reviewed.")
    if len(diff) > MAX_DIFF:
        diff = diff[:MAX_DIFF] + "\n[The diff is longer than this and was cut off here.]"
        gap, partial = "Only part of the change was reviewed.", True
        notes.append("The diff was too long, so only the start of it was reviewed.")
    change = f"Pull request {repo}#{number}: {pull['title']}\n\n{pull['body'] or ''}\n\n{diff}"
    # A pull request from a branch in the repository comes from someone who can already push to it.
    head = pull["head"]["repo"]
    inside = head is not None and head["full_name"] == repo
    if inside:
        # Never the pull request's own branch, whose files could carry settings for Claude.
        branch = pull["base"]["repo"]["default_branch"]
        place = ("public-repos", "Read,Grep,Glob", f"https://github.com/{repo}#{branch}")
    else:
        place = ("no-github", "", None)
    agents = REVIEWERS if inside else (OUTSIDE,)
    print(f"{repo}#{number}: {', '.join(agents)}", flush=True)

    def run(agent):
        try:
            session, answer = ask(agent, *place, f"{FINDINGS_FORMAT}\n{change}")
            found = read_findings(answer, agent.removesuffix("-review"))
            release(session)
        except SecretError:
            raise
        except Exception as error:  # The other reviewers' findings are still worth posting.
            print(f"{agent} failed: {error!r}", file=sys.stderr, flush=True)
            return None
        return found

    with ThreadPoolExecutor() as pool:
        results = list(pool.map(run, agents))
    if all(found is None for found in results):
        raise ReviewError("no reviewer finished")
    complete = None not in results
    for agent, found in zip(agents, results):
        if found is None:
            notes.append(f"The {agent.removesuffix('-review')} reviewer did not finish. {RETRY}")
        elif len(found) > MAX_FINDINGS:
            name = agent.removesuffix("-review")
            total = len(found)
            worst = f"Only the {MAX_FINDINGS} worst are used."
            notes.append(f"The {name} reviewer found {total} problems. {worst}")
            if found[MAX_FINDINGS]["severity"] in BLOCKING:  # They are sorted, worst first.
                gap, partial = "Some critical or high problems were left out.", True
    kept, removed = [finding for found in results for finding in (found or [])[:MAX_FINDINGS]], []

    # Outside text never reaches an agent that has tools, so those findings go unchallenged.
    if kept and inside:
        numbered = json.dumps([{"number": n, **f} for n, f in enumerate(kept, 1)], indent=1)
        try:
            prompt = f"{VERDICT_FORMAT}\nFindings:\n{numbered}\n\n{change}"
            session, answer = ask(CHALLENGER, *place, prompt)
            kept, removed = judge(kept, answer)
            release(session)
        except SecretError:
            raise
        except Exception as error:
            print(f"challenge-review failed: {error!r}", file=sys.stderr, flush=True)
            notes.append(f"The challenger did not finish, so these findings are unchecked. {RETRY}")
            complete = False

    sha = pull["head"]["sha"]
    on_lines = [f for f in sorted(kept, key=rank) if (f["file"], f["line"]) in shown]
    comments = [
        {"path": f["file"], "line": f["line"], "side": "RIGHT", "body": fit([describe(repo, sha, f, True)])}
        for f in on_lines
    ]
    texts = summary(repo, sha, kept, removed, notes, complete, on_lines), comments
    posted = post(token, repo, number, sha, texts, summary(repo, sha, kept, removed, notes, complete))
    # GitHub lets "neutral" through a required check, so whatever needs a person is "action_required".
    serious = sum(finding["severity"] in BLOCKING for finding in kept)
    if serious:
        result = "failure", f"{count_of(kept)} Critical or high: {serious}."
    elif not complete:
        result = "action_required", "The review is incomplete."
    elif gap:
        result = "action_required", gap
    elif not inside:
        result = "action_required", f"{count_of(kept)} A person must check outside changes."
    else:
        result = "success", count_of(kept) + (" None is critical or high." if kept else "")
    checked = finish_check(token, repo, check, *result, posted["html_url"])
    if complete and not partial:  # Otherwise it does not replace an earlier one.
        collapse_older(token, repo, number, posted["node_id"])
    return checked and complete


def main():
    """Review what is labelled and return whether any review failed or is incomplete."""
    failed = not clean_up()
    for repo, pull in list(labelled(github_token())):
        number = pull["number"]
        issue = f"{GITHUB}/repos/{repo}/issues/{number}"
        # Tokens last an hour, so each review gets its own.
        token = github_token()
        # Removed first, so a review that fails is not started again every few minutes.
        call("DELETE", f"{issue}/labels/{LABEL}", token)
        check = None
        try:
            # Read again, because there may have been a push since the list was made.
            pull = json.loads(call("GET", f"{GITHUB}/repos/{repo}/pulls/{number}", token))
            check = start_check(token, repo, pull["head"]["sha"])
            if not review(token, repo, pull, check):
                failed = True  # So a missing agent shows as a failed job, not only in comments.
        except Exception as error:  # One bad review must not stop the others.
            failed = True
            print(f"{repo}#{number} failed: {error!r}", file=sys.stderr, flush=True)
            link = f"https://github.com/{repo}/pull/{number}"
            try:
                text = f"{UNFINISHED} {RETRY}"
                link = json.loads(call("POST", f"{issue}/comments", token, {"body": text}))["html_url"]
            except Exception as error:  # The check still has to be finished.
                print(f"{repo}#{number}: no comment: {error!r}", file=sys.stderr, flush=True)
            if check is not None:
                title = "The review did not finish."
                finish_check(token, repo, check, "action_required", title, link)
    return failed


if __name__ == "__main__":
    sys.exit(main())
