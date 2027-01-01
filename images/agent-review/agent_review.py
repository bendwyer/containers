"""Review every open pull request that carries the agent-review label.

Three reviewers each look for one kind of problem, then a challenger tries to disprove what they
found. None of them holds a credential that can write to GitHub. This job fetches the diff, checks
the answers and posts them.
"""

import hashlib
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
Reply with one JSON object and nothing else. Always include both keys, and if you find nothing, set
"findings" to []:
{"risk": {"level": "critical|high|medium|low", "reason": "<one short sentence>"},
 "findings": [{"severity": "critical|high|medium|low", "file": "<path>",
  "line": <line in the new file, or null>, "title": "<the problem in under 12 words>",
  "description": "<what goes wrong, and when>", "remediation": "<the fix>"}]}
The risk is how much harm the change could do if it went wrong, and how hard that is to undo. Rate
it even if you find nothing. It is about what the change touches, not the problems you found:
- low: little or nothing that runs is affected, and a revert undoes it.
- medium: one service could break, and a revert undoes it.
- high: several services could break, or access could become wider than intended.
- critical: data or secrets could be lost or exposed, or a revert would not undo the harm.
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
      reviews(last: 100) { nodes { id body isMinimized viewerDidAuthor commit { oid } } }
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
            value, end = decoder.raw_decode(answer, start.start())
        except ValueError:
            continue
        if wanted(value, answer[: start.start()], answer[end:]):
            return value
    raise ReviewError("an answer was not the JSON it was asked for")


def is_review(value, before, after):
    findings = value.get("findings")
    if not isinstance(findings, list):
        return False
    if findings:
        return all(isinstance(item, dict) and "title" in item for item in findings)
    # An empty list counts only on lines of its own at the end, not inside a sentence.
    alone = re.search(r"(?:^|\n)\s*(?:```(?:json)?\s*)?$", before)
    return bool(alone and re.fullmatch(r"\s*(?:```)?\s*", after))


def is_verdict(value, before, after):
    return "kept" in value or "removed" in value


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


def read_review(answer, reviewer):
    """Return the findings, worst first, and the risk rating, or None if it is missing or odd."""
    value = parse(answer, "{", is_review)
    rating, risk = value.get("risk"), None
    if isinstance(rating, dict) and rating.get("level") in SEVERITIES:
        reason = clean(rating.get("reason"), 300)
        risk = {"severity": rating["level"], "reason": reason, "reviewer": reviewer}
    findings = []
    for item in value["findings"]:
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
    return sorted(findings, key=rank), risk


def judge(findings, answer):
    """Apply the challenger's answer. A finding it forgot, or used twice, is kept as it was."""
    verdict = parse(answer, "{", is_verdict)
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


def count_overruled(kept, removed):
    """Count the serious problems that only the challenger's word keeps from failing the check."""
    dismissed = sum(f["severity"] in BLOCKING for f in removed)
    # One step down is ordinary judgment. Two or more is not.
    return dismissed + sum("was" in f and rank(f) - SEVERITIES.index(f["was"]) > 1 for f in kept)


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


def problems(count):
    return f"{count} problem{'' if count == 1 else 's'}"


def count_of(kept):
    return f"{problems(len(kept))} found." if kept else "No problems found."


def risk_line(risks):
    """Show the highest rating, so one misled reviewer cannot lower it. It never affects the check."""
    if not risks:
        return "**Risk: not rated**"
    worst = min(risks, key=rank)
    return f"**Risk: {worst['severity']}** ({worst['reviewer']}) {markdown(worst['reason'])}".rstrip()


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


def fingerprint(pull, diff):
    """Identify everything the agents are told about a change, and where it comes from."""
    # A fork can hold the same commit as a branch here, whose pass it must not get.
    source = [pull["number"], (pull["head"]["repo"] or {}).get("full_name")]
    told = [*source, pull["title"], pull["body"], pull["base"]["ref"], diff]
    return hashlib.sha256(json.dumps(told).encode()).hexdigest()


def graphql(token, query, **variables):
    body = {"query": query, "variables": variables}
    answer = json.loads(call("POST", f"{GITHUB}/graphql", token, body))
    if answer.get("errors"):
        raise ReviewError(f"GitHub refused: {answer['errors']}")
    return answer["data"]


def own_results(token, repo, number):
    """Return this job's comments and its reviews on a pull request, oldest first."""
    owner, name = repo.split("/")
    found = graphql(token, RESULTS, owner=owner, name=name, number=number)
    pull = found["repository"]["pullRequest"]

    def ours(result):
        # Anyone could copy the opening words, and the App may post other things.
        return result["viewerDidAuthor"] and result["body"].startswith((NOTE, UNFINISHED))

    return [list(filter(ours, pull[kind]["nodes"])) for kind in ("comments", "reviews")]


def find_same(token, repo, number, mark):
    """Return the newest finished check if it covered exactly this change."""
    try:
        _, reviews = own_results(token, repo, number)
        if not reviews:
            return None
        # After a rebase the earlier review is on a commit the pull request no longer has.
        url = f"{GITHUB}/repos/{repo}/commits/{reviews[-1]['commit']['oid']}/check-runs"
        query = f"?check_name={LABEL}&filter=all&per_page=100"
        finished = [
            check
            for check in json.loads(call("GET", url + query, token))["check_runs"]
            # A workflow could make a check with the same name and mark.
            if check["app"]["client_id"] == os.environ["APP_CLIENT_ID"] and check["status"] == "completed"
        ]
        # An older one may match too, but a newer result must not be undone.
        newest = max(finished, key=lambda check: check["id"], default=None)
        if newest and newest["external_id"] == mark:
            return newest
    except Exception as error:  # Only costs another review.
        print(f"{repo}#{number}: earlier result not found: {error!r}", file=sys.stderr, flush=True)
    return None


def collapse_older(token, repo, number, newest):
    """Fold this job's earlier results. Conversations stay open until a person resolves them."""
    try:
        comments, reviews = own_results(token, repo, number)
        for result in comments + reviews:
            if not result["isMinimized"] and result["id"] != newest:
                graphql(token, COLLAPSE, id=result["id"])
    except Exception as error:  # Only looks are affected.
        print(f"{repo}#{number}: older results not collapsed: {error!r}", file=sys.stderr, flush=True)


def start_check(token, repo, sha):
    """Show on the commit that a review is running, which also replaces an earlier pass."""
    body = {"name": LABEL, "head_sha": sha, "status": "in_progress"}
    return json.loads(call("POST", f"{GITHUB}/repos/{repo}/check-runs", token, body))["id"]


def finish_check(token, repo, check, conclusion, title, link, mark=None):
    """Show the result on the check and return whether that worked. Until then it is not a pass.

    With a mark, a later review of the same change reuses the result.
    """
    output = {"title": title, "summary": f"[Read the review]({link})"}
    body = {"status": "completed", "conclusion": conclusion, "details_url": link, "output": output}
    if mark:
        body["external_id"] = mark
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
    mark = fingerprint(pull, diff)
    if same := find_same(token, repo, number, mark):
        print(f"{repo}#{number}: nothing changed since {same['details_url']}", flush=True)
        result = same["conclusion"], same["output"]["title"], same["details_url"]
        return finish_check(token, repo, check, *result, mark)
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
            found = read_review(answer, agent.removesuffix("-review"))
            release(session)
        except SecretError:
            raise
        except Exception as error:  # The other reviewers' findings are still worth posting.
            print(f"{agent} failed: {error!r}", file=sys.stderr, flush=True)
            return None
        return found

    with ThreadPoolExecutor() as pool:
        answers = list(pool.map(run, agents))
    if not any(answers):
        raise ReviewError("no reviewer finished")
    results = [answer and answer[0] for answer in answers]
    risks = [answer[1] for answer in answers if answer and answer[1]]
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

    if overruled := count_overruled(kept, removed):
        which = f"The challenger dismissed or lowered {problems(overruled)} rated critical or high."
        notes.append(f"{which} A person must check that.")
    notes.insert(0, risk_line(risks))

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
    elif overruled:
        result = "action_required", f"Critical or high, but overruled: {overruled}. A person must check."
    elif not inside:
        result = "action_required", f"{count_of(kept)} A person must check outside changes."
    else:
        result = "success", count_of(kept) + (" None is critical or high." if kept else "")
    checked = finish_check(token, repo, check, *result, posted["html_url"], mark if complete else None)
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
