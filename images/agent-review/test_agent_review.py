"""Runs the whole job against stand-ins for GitHub and Omnigent.

ALLOWED is every request the job may make. Anything else fails the test, so giving the job a new
ability means changing this list on purpose.
"""

import contextlib
import functools
import io
import json
import os
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

REPO = r"/gh/repos/me/[a-z]+"
ALLOWED = [
    ("POST", r"/gh/app/installations/42/access_tokens"),
    ("GET", r"/gh/installation/repositories\?per_page=100"),
    ("GET", REPO + r"/pulls\?state=open&per_page=100"),
    ("GET", REPO + r"/pulls/\d+"),
    ("DELETE", REPO + r"/issues/\d+/labels/agent-review"),
    ("POST", REPO + r"/issues/\d+/comments"),
    ("POST", REPO + r"/pulls/\d+/reviews"),
    ("POST", r"/gh/graphql"),  # Only the two requests in GRAPHQL.
    ("POST", REPO + r"/check-runs"),
    ("GET", REPO + r"/commits/\w+/check-runs\?check_name=agent-review&filter=all&per_page=100"),
    ("PATCH", REPO + r"/check-runs/\d+"),
    ("POST", r"/om/oauth/token"),
    ("GET", r"/om/v1/agents"),
    ("POST", r"/om/v1/sessions"),
    ("GET", r"/om/v1/sessions\?visibility=mine&order=asc&limit=1000"),
    ("PUT", r"/om/v1/sessions/s\d+/permissions"),
    ("GET", r"/om/v1/sessions/s\d+"),
    ("GET", r"/om/v1/sessions/s\d+/items\?order=desc&limit=20"),
    ("DELETE", r"/om/v1/sessions/s\d+"),
]
GRAPHQL = (  # Exact apart from spacing.
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) { pullRequest(number: $number) {"
    " comments(last: 100) { nodes { id body isMinimized viewerDidAuthor } }"
    " reviews(last: 100) { nodes { id body isMinimized viewerDidAuthor commit { oid } } } } } }",
    "mutation($id: ID!) {"
    " minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) { clientMutationId } }",
)
GITHUB_TOKEN, OMNIGENT_TOKEN, MACHINE_SECRET = "github-token", "omnigent-token", "machine-secret"
PULL_URL = "https://github.com/me/app/pull/1"
COMMENT_URL = PULL_URL + "#issuecomment-1"
INSIDE = ("correctness-review", "security-review", "intent-review")
AGENTS = (*INSIDE, "challenge-review", "outside-pr-review")


DIFF = """\
diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -5,4 +5,4 @@ def main():
 same
--- a/looks/like/a/header
-gone
+++ b/looks/like/a/header
+new
 same
@@ -41 +40 @@
-old
+new
\\ No newline at end of file
diff --git a/gone.txt b/gone.txt
--- a/gone.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-one
-two
diff --git a/with space.txt b/with space.txt
--- /dev/null
+++ b/with space.txt\t
@@ -0,0 +1 @@
+one
"""


def finding(**changes):
    return {
        "severity": "high",
        "file": "src/app.py",
        "line": 7,
        "title": "Breaks",
        "description": "It breaks.",
        "remediation": "Mend it.",
    } | changes


def review(findings, level="low", reason="Only a script."):
    return {"risk": {"level": level, "reason": reason}, "findings": findings}


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_any(self):
        world, path = self.server.world, self.path
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        auth = self.headers.get("Authorization", "").removeprefix("Bearer ")
        world.requests.append((self.command, path, body))
        status, answer = 200, {}
        if not any(m == self.command and re.fullmatch(p, path) for m, p in ALLOWED):
            world.problems.append(f"not allowed: {self.command} {path}")
            status = 500
        elif path.endswith("/access_tokens"):
            answer = {"token": GITHUB_TOKEN}
        elif path == "/om/oauth/token":
            answer = {"access_token": OMNIGENT_TOKEN}
        elif auth != (GITHUB_TOKEN if path.startswith("/gh") else OMNIGENT_TOKEN):
            world.problems.append(f"wrong credential: {self.command} {path}")
        elif path.startswith("/gh/installation/"):
            answer = {"repositories": world.repos}
        elif "/pulls?" in path:
            answer = [p for p in world.pulls if path.startswith(f"/gh/repos/{p['in']}/")]
        elif re.search(r"/pulls/\d+$", path):
            if self.headers["Accept"] == "application/vnd.github.diff":
                answer = world.diff
                world.pushed |= world.pushed_late
            else:
                number = int(path.rsplit("/", 1)[1])
                answer = next(p for p in world.pulls if p["number"] == number) | world.pushed
        elif path.endswith(("/comments", "/reviews")):
            answer = {"html_url": COMMENT_URL, "node_id": "newest"}
            refused = world.lines_refused and path.endswith("/reviews")
            status = 500 if world.comments_down else 422 if refused else 201
        elif path == "/gh/graphql":
            query = json.loads(body)["query"]
            if " ".join(query.split()) not in GRAPHQL:
                world.problems.append(f"not allowed: {query}")
            nodes = {kind: {"nodes": world.results.get(kind, [])} for kind in ("comments", "reviews")}
            answer = {"data": {"repository": {"pullRequest": nodes}}}
            if world.graphql_down and "minimizeComment" in query:
                answer = {"data": {"minimizeComment": None}, "errors": [{"type": "FORBIDDEN"}]}
        elif "/commits/" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            answer = {"check_runs": [c for c in world.earlier if c["head_sha"] == sha]}
            status = 500 if world.checks_down == "GET" else 200
        elif "/check-runs" in path:
            answer = {"id": 7}
            status = 500 if world.checks_down == self.command else 200
        elif "/sessions?" in path:
            answer = {"data": world.old}
        elif path == "/om/v1/agents":
            answer = {"data": [{"name": name, "id": f"id-{name}"} for name in AGENTS]}
        elif path == "/om/v1/sessions":
            with world.lock:
                world.sessions.append(json.loads(body)["agent_id"].removeprefix("id-"))
                answer = {"id": f"s{len(world.sessions)}"}
        elif "/items?" in path:
            agent = world.agent(path)
            text = world.answers.get(agent, {"kept": []} if agent == "challenge-review" else [])
            if isinstance(text, list):
                text = review(text, **world.risks.get(agent, {}))
            part = {"type": "output_text", "text": text if isinstance(text, str) else json.dumps(text)}
            answer = {"data": [{"type": "message", "role": "assistant", "content": [part]}]}
        elif re.fullmatch(r"/om/v1/sessions/s\d+", path) and self.command == "GET":
            answer = {"status": "failed" if world.agent(path) in world.broken else "idle"}
        data = (answer if isinstance(answer, str) else json.dumps(answer)).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any


def pull(number=1, repo="me/app", head="me/app", labels=("agent-review",), title="A change"):
    return {
        "in": repo,
        "number": number,
        "title": title,
        "body": None,
        "labels": [{"name": name} for name in labels],
        "head": {"repo": head and {"full_name": head}, "ref": "evil-branch", "sha": "abc123"},
        "base": {"repo": {"default_branch": "main"}, "ref": "main"},
    }


class AgentReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.key = (
            rsa.generate_private_key(65537, 2048)
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode()
        )
        os.environ.update(
            OMNIGENT_URL=base + "/om",
            GITHUB_URL=base + "/gh",
            MACHINE_CLIENT_ID="machine",
            MACHINE_CLIENT_SECRET=MACHINE_SECRET,
            APP_CLIENT_ID="app",
            APP_INSTALLATION_ID="42",
            APP_PRIVATE_KEY=cls.key,
            ADMINS="first second",
        )
        import agent_review

        cls.job = agent_review
        # Each load checks the key again, which took most of the time these tests need.
        load = functools.cache(serialization.load_pem_private_key)
        loading = mock.patch("jwt.algorithms.load_pem_private_key", load)
        loading.start()
        cls.addClassCleanup(loading.stop)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.world = self
        self.requests, self.problems = [], []
        self.repos = [{"full_name": "me/app", "private": False}]
        self.job.SECRETS = {MACHINE_SECRET}
        self.pulls, self.diff = [pull()], "+ a line"
        self.lock, self.sessions = threading.Lock(), []
        self.answers, self.broken = {}, ()
        self.old, self.pushed, self.pushed_late = [], {}, {}
        self.checks_down, self.comments_down, self.lines_refused = None, False, False
        self.results, self.graphql_down = {}, False
        self.risks, self.earlier = {}, []

    def agent(self, path):
        return self.sessions[int(re.search(r"/s(\d+)", path).group(1)) - 1]

    def run_job(self):
        self.log = io.StringIO()
        with (
            mock.patch.object(self.job.time, "sleep"),
            contextlib.redirect_stdout(self.log),
            contextlib.redirect_stderr(self.log),
        ):
            failed = self.job.main()
        self.assertEqual(self.problems, [])
        return failed

    def sent(self, method, ending):
        return [json.loads(b or "null") for m, p, b in self.requests if m == method and p.endswith(ending)]

    def comment(self):
        (body,) = self.sent("POST", "/reviews") + self.sent("POST", "/comments")
        return body["body"]

    def collapsed(self):
        sent = self.sent("POST", "/graphql")
        return [body["variables"]["id"] for body in sent if "minimizeComment" in body["query"]]

    def check(self):
        (start,), (end,) = self.sent("POST", "/check-runs"), self.sent("PATCH", "/check-runs/7")
        self.assertEqual((start["name"], start["status"]), ("agent-review", "in_progress"))
        self.assertEqual(end["details_url"], PULL_URL if self.comments_down else COMMENT_URL)
        return start["head_sha"], end["conclusion"]

    def render(self, **changes):
        found, _ = self.job.read_review(json.dumps(review([finding(**changes)])), "security")
        return self.job.summary("me/app", "abc123", found, [], [])

    def prompts(self):
        return {
            body["agent_id"].removeprefix("id-"): body["initial_input"]["data"]["content"][0]["text"]
            for body in self.sent("POST", "/v1/sessions")
        }

    def deleted(self):
        return sorted(self.agent(p) for m, p, _ in self.requests if m == "DELETE" and "/sessions/" in p)

    def test_branches_get_read_only_agents_on_the_default_branch(self):
        self.answers["security-review"] = [finding()]
        self.assertFalse(self.run_job())
        sessions = self.sent("POST", "/v1/sessions")
        self.assertEqual(sorted(self.sessions), sorted([*INSIDE, "challenge-review"]))
        for session in sessions:
            self.assertEqual(session["sandbox_profile_id"], "public-repos")
            self.assertEqual(session["workspace"], "https://github.com/me/app#main")
            self.assertEqual(
                session["terminal_launch_args"],
                [
                    "--restricted",
                    "--strict-mcp-config",
                    "--permission-mode",
                    "dontAsk",
                    "--tools=Read,Grep,Glob",
                ],
            )
        self.assertEqual(self.deleted(), sorted(self.sessions))

    def test_outside_pull_requests_get_no_tools_and_no_checkout(self):
        for head in ("stranger/app", None):  # None is a fork that was deleted.
            with self.subTest(head=head):
                self.setUp()
                self.pulls = [pull(head=head)]
                self.answers["outside-pr-review"] = [finding()]
                self.assertFalse(self.run_job())
                # Nothing else may see it, the challenger included.
                (session,) = self.sent("POST", "/v1/sessions")
                self.assertEqual(session["agent_id"], "id-outside-pr-review")
                self.assertEqual(session["sandbox_profile_id"], "no-github")
                self.assertIsNone(session["workspace"])
                self.assertIn("--restricted", session["terminal_launch_args"])
                self.assertEqual(session["terminal_launch_args"][-1], "--tools=")
                self.assertIn("It breaks", self.comment())

    def test_only_labelled_pull_requests_in_public_repositories(self):
        self.repos.append({"full_name": "me/secret", "private": True})
        self.pulls = [pull(labels=()), pull(labels=("agent-review-later",)), pull(repo="me/secret")]
        self.assertFalse(self.run_job())
        self.assertEqual(self.sent("POST", "/v1/sessions"), [])
        self.assertEqual(self.sent("POST", "/comments") + self.sent("POST", "/reviews"), [])

    def test_github_token_can_only_work_with_pull_requests_and_checks(self):
        self.run_job()
        for body in self.sent("POST", "/access_tokens"):
            self.assertEqual(body, {"permissions": {"checks": "write", "pull_requests": "write"}})

    def test_no_credential_reaches_the_sandbox(self):
        self.run_job()
        session = json.dumps(self.sent("POST", "/v1/sessions"))
        for secret in (GITHUB_TOKEN, OMNIGENT_TOKEN, MACHINE_SECRET, "PRIVATE KEY"):
            self.assertNotIn(secret, session)

    def test_answers_with_a_secret_are_held_back(self):
        self.job.SECRETS.add(GITHUB_TOKEN)
        for secret in (
            GITHUB_TOKEN,
            MACHINE_SECRET,
            self.key,
            "ghs_" + "a" * 36,
            "github_pat_" + "a" * 40,
            "sk-ant-oat01-" + "a" * 20,
            "eyJhbGciOiJSUzI1NiJ9.e30.x",
        ):
            # Invisible characters, formatting and the field it sits in must not hide it.
            for name, hidden in {
                "plain": secret,
                "split": secret[:5] + "\u200b" + secret[5:],
                "code": secret[:5] + "``" + secret[5:],
            }.items():
                for field in ("title", "description", "remediation", "file"):
                    with self.subTest(secret=secret[:12], name=name, field=field):
                        with self.assertRaises(self.job.SecretError):
                            self.render(**{field: f"Found {hidden}"})
                # The finished comment is checked too.
                self.assertTrue(self.job.holds_secret(self.job.markdown(secret)))
        self.assertFalse(self.job.holds_secret(self.render()))
        self.job.SECRETS.add("a`b")
        self.assertTrue(self.job.holds_secret("x a`b"))
        self.answers["security-review"] = [finding(title=f"Found {GITHUB_TOKEN}")]
        self.assertTrue(self.run_job())
        self.assertIn("did not finish", self.comment())
        self.assertNotIn(GITHUB_TOKEN, self.comment() + self.log.getvalue())

    def test_a_secret_is_found_before_it_is_cut_short(self):
        self.job.SECRETS.add(GITHUB_TOKEN)
        for field, limit in (("title", 200), ("description", 2000), ("remediation", 1000), ("file", 300)):
            with self.subTest(field), self.assertRaises(self.job.SecretError):
                self.render(**{field: "x" * (limit - 10) + " " + GITHUB_TOKEN})
        self.answers["security-review"] = [finding()]
        reason = "x" * 990 + " " + GITHUB_TOKEN
        self.answers["challenge-review"] = {"removed": [{"from": [1], "reason": reason}]}
        self.assertTrue(self.run_job())
        self.assertNotIn(GITHUB_TOKEN[:5], self.comment())

    def test_the_worst_findings_are_kept_when_there_are_too_many(self):
        self.answers["security-review"] = [finding(severity="low")] * 30 + [finding(severity="critical")]
        self.assertFalse(self.run_job())
        self.assertIn("The security reviewer found 31 problems. Only the 30 worst are used.", self.comment())
        self.assertIn("#### Critical: Breaks", self.comment())

    def test_reviewers_free_their_slots_before_the_challenger_starts(self):
        self.answers["security-review"] = [finding()]
        self.run_job()
        events = [(m, p) for m, p, _ in self.requests if "/sessions" in p and m in ("POST", "DELETE")]
        last = max(i for i, (m, _) in enumerate(events) if m == "POST")
        self.assertEqual([m for m, _ in events[:last]].count("DELETE"), 3)

    def test_json_is_found_among_other_text(self):
        none = json.dumps(review([]))
        answer = f"I checked `{{}}` and `{none}`.\n" + json.dumps(review([finding()])) + "\nSee {x}."
        self.assertEqual(len(self.job.read_review(answer, "security")[0]), 1)
        fenced = f"```json\n{none}\n```"
        for empty in (none, f" {none}\n", fenced, f"No issues.\n\n{none}", f"None.\n{fenced}\n"):
            findings, risk = self.job.read_review(empty, "security")
            self.assertEqual((findings, risk["severity"]), ([], "low"))
        for unclear in (f"{none}\nis wrong, I could not finish.", f"I could not finish: {none}"):
            with self.assertRaises(self.job.ReviewError):
                self.job.read_review(unclear, "security")

    def test_the_highest_risk_is_shown_and_never_affects_the_check(self):
        self.risks = {
            "security-review": {"level": "critical", "reason": "It deletes @someone's `data`."},
            "intent-review": {"level": "medium"},
        }
        self.run_job()
        self.assertIn("**Risk: critical** (security) It deletes `@someone's` `data`\\.", self.comment())
        self.assertEqual(self.check(), ("abc123", "success"))
        # A rating that is missing or odd hides nothing and loses no finding.
        for odd in (None, "low", {}, {"level": "none"}, {"level": ["low"]}):
            with self.subTest(odd):
                self.setUp()
                self.answers["security-review"] = {"risk": odd, "findings": [finding()]}
                self.risks = {"correctness-review": {"level": "high", "reason": ["x"]}}
                self.run_job()
                self.assertIn("**Risk: high** (correctness)\n", self.comment())
                self.assertEqual(self.check(), ("abc123", "failure"))
        self.setUp()
        self.answers = dict.fromkeys(INSIDE, {"findings": []})
        self.run_job()
        self.assertIn("**Risk: not rated**", self.comment())
        self.assertEqual(self.check(), ("abc123", "success"))

    def test_a_secret_in_the_risk_is_held_back(self):
        self.risks["security-review"] = {"reason": f"It has {GITHUB_TOKEN}"}
        self.assertTrue(self.run_job())
        self.assertIn("did not finish", self.comment())
        self.assertNotIn(GITHUB_TOKEN, self.comment() + self.log.getvalue())

    def review_once(self):
        """Run a review, then forget it apart from what GitHub would still know."""
        self.run_job()
        (start,), (end,) = self.sent("POST", "/check-runs"), self.sent("PATCH", "/check-runs/7")
        mine = {"app": {"client_id": "app"}, "external_id": None, "id": 5}
        self.earlier = [mine | start | end]
        body = {"body": self.job.NOTE, "viewerDidAuthor": True, "isMinimized": False}
        self.results["reviews"] = [body | {"id": "first", "commit": {"oid": start["head_sha"]}}]
        self.requests, self.sessions = [], []

    def test_an_unchanged_pull_request_keeps_its_result_without_a_new_review(self):
        rebased = {"head": {"repo": {"full_name": "me/app"}, "ref": "b", "sha": "def456"}}
        for answers, conclusion in (
            ({}, "success"),
            ({"security-review": [finding()]}, "failure"),
            (
                {
                    "security-review": [finding()],
                    "challenge-review": {"removed": [{"from": [1], "reason": "Handled."}]},
                },
                "action_required",
            ),
        ):
            for pushed, sha in (({}, "abc123"), (rebased, "def456")):
                with self.subTest(conclusion=conclusion, sha=sha):
                    self.setUp()
                    self.answers = answers
                    self.review_once()
                    self.pushed = pushed
                    self.assertFalse(self.run_job())
                    self.assertEqual(self.sessions, [])
                    self.assertEqual(self.sent("POST", "/reviews") + self.sent("POST", "/comments"), [])
                    self.assertEqual(self.collapsed(), [])
                    self.assertEqual(self.check(), (sha, conclusion))
                    (end,) = self.sent("PATCH", "/check-runs/7")
                    self.assertEqual(end["output"], self.earlier[0]["output"])

    def test_anything_else_gets_a_new_review(self):
        other = {"base": {"repo": {"default_branch": "main"}, "ref": "other"}}

        def change_check(**changes):
            self.earlier[0] |= changes

        for name, change in {
            "diff": lambda: setattr(self, "diff", "+ another line"),
            "title": lambda: setattr(self, "pulls", [pull(title="Another")]),
            "description": lambda: setattr(self, "pushed", {"body": "Now described"}),
            "base": lambda: setattr(self, "pushed", other),
            "check from another app": lambda: change_check(app={"client_id": "someone"}),
            "newer result for another change": lambda: self.earlier.append(
                self.earlier[0] | {"id": 6, "external_id": "other", "conclusion": "failure"}
            ),
            "newer result that did not finish": lambda: self.earlier.insert(
                0, self.earlier[0] | {"id": 6, "external_id": None}
            ),
            "another pull request": lambda: setattr(self, "pulls", [pull(number=2)]),
            "check without an app": lambda: change_check(app=None),
            "check still running": lambda: change_check(status="in_progress"),
            "review by someone else": lambda: self.results["reviews"][0].update(viewerDidAuthor=False),
            "commit is gone": lambda: self.results["reviews"][0].update(commit=None),
            "checks cannot be read": lambda: setattr(self, "checks_down", "GET"),
        }.items():
            with self.subTest(name):
                self.setUp()
                self.review_once()
                change()
                self.assertFalse(self.run_job())
                self.assertEqual(sorted(self.sessions), sorted(INSIDE))

    def test_a_fork_does_not_get_the_pass_of_a_branch(self):
        for head in ("stranger/app", None):
            with self.subTest(head=head):
                self.setUp()
                self.review_once()
                self.pulls = [pull(head=head)]
                self.assertFalse(self.run_job())
                self.assertEqual(self.sessions, ["outside-pr-review"])
                self.assertEqual(self.check(), ("abc123", "action_required"))

    def test_the_newest_result_is_reused_while_a_check_is_running(self):
        self.review_once()
        self.earlier += [
            self.earlier[0] | {"id": 4, "external_id": "other"},
            self.earlier[0] | {"id": 7, "external_id": None, "status": "in_progress"},
            self.earlier[0] | {"id": 8, "external_id": "x", "app": {"client_id": "someone"}},
        ]
        self.assertFalse(self.run_job())
        self.assertEqual(self.sessions, [])

    def test_an_unfinished_review_is_never_reused(self):
        for broken in (("intent-review",), AGENTS):
            with self.subTest(broken):
                self.setUp()
                self.broken = broken
                self.review_once()
                self.assertIsNone(self.earlier[0]["external_id"])
                self.broken = ()
                self.assertFalse(self.run_job())
                self.assertEqual(sorted(self.sessions), sorted(INSIDE))

    def test_the_comment_shows_each_finding_with_a_link(self):
        self.answers["security-review"] = [finding(severity="low"), finding(title="Worse", line=None)]
        self.run_job()
        text = self.comment()
        self.assertIn("**2 problems found.**", text)
        self.assertLess(text.index("#### High: Worse"), text.index("#### Low: Breaks"))
        url = "https://github.com/me/app/blob/abc123/src/app.py"
        self.assertIn(f"[`src/app.py:7`]({url}#L7) (security)", text)
        self.assertIn(f"[`src/app.py`]({url}) (security)", text)
        self.assertIn("**Fix:** Mend it\\.", text)

    def test_findings_on_changed_lines_get_their_own_conversation(self):
        self.diff = DIFF
        self.answers["security-review"] = [
            finding(title="Changed", severity="low"),
            finding(title="Worse", line=6),
            finding(title="Elsewhere", line=70),
            finding(title="Whole file", line=None),
            finding(title="Other file", file="src/other.py"),
        ]
        self.run_job()
        (review,) = self.sent("POST", "/reviews")
        self.assertEqual(self.sent("POST", "/comments"), [])
        self.assertEqual((review["event"], review["commit_id"]), ("COMMENT", "abc123"))
        places = [(c["path"], c["line"], c["side"]) for c in review["comments"]]
        self.assertEqual(places, [("src/app.py", 6, "RIGHT"), ("src/app.py", 7, "RIGHT")])
        self.assertTrue(review["comments"][0]["body"].startswith("**High: Worse** (security)\n\nIt breaks"))
        url = "https://github.com/me/app/blob/abc123/src/app.py"
        self.assertIn(
            "**5 problems found.**\n\n**Risk: low** (correctness) Only a script\\.\n\n"
            "On the changed lines below:\n\n"
            f"- High: Worse ([`src/app.py:6`]({url}#L6))\n- Low: Changed ([`src/app.py:7`]({url}#L7))\n\n",
            review["body"],
        )
        for title in ("Changed", "Worse", "Elsewhere", "Whole file", "Other file"):
            self.assertEqual(review["body"].count(f": {title}"), 1, title)
        self.assertEqual(review["body"].count("It breaks"), 3)

    def test_only_lines_the_diff_shows_count_as_changed(self):
        lines = self.job.lines_in(DIFF)
        self.assertEqual({n for path, n in lines if path == "src/app.py"}, {5, 6, 7, 8, 40})
        self.assertEqual({n for path, n in lines if path == "with space.txt"}, {1})
        # A deleted file has no new lines, and text that looks like a header is not one.
        self.assertEqual({path for path, _ in lines}, {"src/app.py", "with space.txt"})

    def test_a_refused_line_puts_everything_in_one_comment(self):
        self.diff, self.lines_refused = DIFF, True
        self.answers["security-review"] = [finding(title="Changed"), finding(title="Elsewhere", line=70)]
        self.assertFalse(self.run_job())
        (body,) = self.sent("POST", "/comments")
        self.assertIn("#### High: Changed", body["body"])
        self.assertIn("#### High: Elsewhere", body["body"])
        self.assertNotIn("lines below", body["body"])
        self.assertEqual(self.check(), ("abc123", "failure"))

    def test_a_secret_on_a_line_is_held_back_too(self):
        with self.assertRaises(self.job.SecretError):
            self.job.post("t", "me/app", 1, "abc", ("ok", [{"body": "ghs_" + "a" * 36}]), "ok")
        self.assertEqual(self.requests, [])

    def test_only_this_jobs_older_results_are_collapsed(self):
        def result(name, body=self.job.NOTE + " x", mine=True, hidden=False):
            return {"id": name, "body": body, "viewerDidAuthor": mine, "isMinimized": hidden}

        self.results = {
            "comments": [
                result("old"),
                result("unfinished", self.job.UNFINISHED),
                result("copied", mine=False),
                result("other", "Nightly report"),
                result("hidden", hidden=True),
            ],
            "reviews": [result("old review"), result("newest"), result("reply", "")],
        }
        self.assertFalse(self.run_job())
        self.assertEqual(self.collapsed(), ["old", "unfinished", "old review"])
        # Binary files are never reviewed, so they do not make a review less complete than the last.
        self.requests, self.sessions, self.diff = [], [], "Binary files a/x and b/x differ"
        self.run_job()
        self.assertEqual(self.collapsed(), ["old", "unfinished", "old review"])
        # A review that saw only part of the change, or lost serious problems, replaces nothing.
        self.requests, self.sessions, self.diff = [], [], "x" * 400_000
        self.run_job()
        self.assertEqual(self.collapsed(), [])
        self.requests, self.sessions, self.diff = [], [], "+ a line"
        self.answers["security-review"] = [finding()] * 31
        self.run_job()
        self.assertEqual(self.collapsed(), [])
        self.answers = {}
        # Neither does one that did not finish.
        for broken in (("intent-review",), AGENTS):
            self.requests, self.sessions, self.broken = [], [], broken
            self.run_job()
            self.assertEqual(self.collapsed(), [])

    def test_failing_to_collapse_does_not_matter(self):
        self.graphql_down = True
        old = {"id": "old", "body": self.job.NOTE, "viewerDidAuthor": True, "isMinimized": False}
        self.results = {"comments": [old]}
        self.assertFalse(self.run_job())
        self.assertEqual(self.check(), ("abc123", "success"))
        self.assertIn("not collapsed: ReviewError", self.log.getvalue())

    def test_nothing_found_needs_no_challenger(self):
        self.assertFalse(self.run_job())
        self.assertEqual(sorted(self.sessions), sorted(INSIDE))
        self.assertIn("No problems found", self.comment())

    def test_the_challenger_can_merge_lower_and_dismiss(self):
        self.answers["correctness-review"] = [finding(title="One"), finding(title="Two")]
        self.answers["security-review"] = [finding(title="Three", severity="critical"), finding(title="Four")]
        self.answers["challenge-review"] = {
            "kept": [{"from": [1, 3], "severity": "low"}],
            "removed": [{"from": [2], "reason": "Handled in `main`."}],
        }
        self.assertFalse(self.run_job())
        text = self.comment()
        self.assertIn("#### Low (was critical): Three", text)
        self.assertIn("(security, correctness)", text)
        self.assertIn("Merged with:\n\n- High: One ([`src/app.py:7`]", text)
        self.assertIn("#### High: Four", text)  # The challenger forgot it, so it stays.
        self.assertIn("Dismissed by the challenger (1)", text)
        self.assertIn("dismissed or lowered 2 problems rated critical or high. A person must", text)
        self.assertIn("- **High: Two**: Handled in `main`\\.", text)

    def test_lowering_critical_to_high_needs_no_extra_note(self):
        self.answers["security-review"] = [finding(severity="critical")]
        self.answers["challenge-review"] = {"kept": [{"from": [1], "severity": "high"}]}
        self.run_job()
        self.assertIn("#### High (was critical): Breaks", self.comment())
        self.assertNotIn("A person must check", self.comment())

    def test_the_challenger_cannot_lose_or_repeat_a_finding(self):
        for verdict in (
            {"kept": [{"from": [1, 1, 9, "1", True, None]}, {"from": [1]}, {}], "removed": [{"from": 1}]},
            {"removed": []},
            {"removed": [{"from": [1]}]},
            {"removed": [{"from": [1], "reason": " \u200b "}]},
            {"removed": [{"from": [1], "reason": ["x"]}]},
        ):
            with self.subTest(verdict=verdict):
                self.setUp()
                self.answers["security-review"] = [finding()]
                self.answers["challenge-review"] = verdict
                self.run_job()
                self.assertEqual(self.comment().count("#### High: Breaks"), 1)
                self.assertEqual(self.check(), ("abc123", "failure"))

    def test_a_failed_challenger_leaves_the_findings_unchecked(self):
        for answer, broken in (("no json", ()), ("{}", ()), ({"kept": 5}, ()), ({}, ("challenge-review",))):
            with self.subTest(answer=answer):
                self.setUp()
                self.answers["security-review"] = [finding()]
                self.answers["challenge-review"], self.broken = answer, broken
                self.assertTrue(self.run_job())
                self.assertIn("**Incomplete review. 1 problem found.**", self.comment())
                self.assertIn("It breaks", self.comment())
                self.assertIn("these findings are unchecked", self.comment())
                self.assertNotIn("challenge-review", self.deleted())

    def test_one_failed_reviewer_does_not_lose_the_others(self):
        self.answers["security-review"], self.broken = [finding()], ("intent-review",)
        self.assertTrue(self.run_job())
        self.assertIn("It breaks", self.comment())
        self.assertIn("The intent reviewer did not finish. Add the `agent-review` label", self.comment())
        self.assertNotIn("intent-review", self.deleted())

    def test_a_missing_reviewer_is_not_a_clean_result(self):
        self.broken = ("security-review",)
        self.assertTrue(self.run_job())
        self.assertIn("**Incomplete review. No problems found.**", self.comment())

    def test_failing_to_delete_a_session_keeps_its_answer(self):
        for error in (OSError("down"), KeyError("access_token"), ValueError("not JSON")):
            with self.subTest(error), mock.patch.object(self.job, "call", side_effect=error):
                with contextlib.redirect_stderr(io.StringIO()) as log:
                    self.job.release("s1")
                self.assertIn("session s1 was not deleted", log.getvalue())

    def test_odd_answers_are_refused_or_repaired(self):
        for answer in ("Looks good.", "[1]", '["x"]', "[{]", "{}"):
            with self.subTest(answer=answer):
                self.setUp()
                self.answers = dict.fromkeys(INSIDE, answer)
                self.assertTrue(self.run_job())
                self.assertIn("did not finish", self.comment())
        self.setUp()
        odd = {"severity": ["x"], "file": None, "line": "7", "title": 3, "description": {}}
        self.answers["security-review"] = "Here it is:\n```json\n" + json.dumps(review([odd])) + "\n```"
        self.assertFalse(self.run_job())
        self.assertIn("#### High:", self.comment())

    def test_agent_text_cannot_add_links_mentions_or_html(self):
        for text in (
            "@someone",
            "see https://evil.test/x now",
            "www.evil.test",
            "me/other#12 and #12 and GH-12",
            "[a](//evil.test) ![a](//evil.test)",
            "<img src=//evil.test><!-- x",
            "</details> # heading",
            "`a` @someone `b",
            "`` @someone ``",
            "me/other#``12 and GH``-12 and @``someone and www``.evil.test",
            "a\n\n# heading\n@someone",
            "$`x`$ $$x$$",
        ):
            for field in ("title", "description", "remediation"):
                with self.subTest(text=text, field=field):
                    body = self.render(**{field: text}).removeprefix(self.job.NOTE).replace("#### High:", "")
                    body = re.sub(r"\[`src/app.py:7`\]\(\S+\)", "", body)
                    # What is left outside code must hold nothing GitHub acts on.
                    outside = re.sub(r"`[^`\n]+`", "", body)
                    self.assertNotRegex(re.sub(r"\\.", "", outside), r"[@#<>\[\]!$`]|://|www\.|GH-")
                    # GitHub links these even when they are escaped.
                    self.assertNotRegex(outside.replace("\\", ""), r"@\w|#\d|GH-\d|://|www\.")

    def test_odd_paths_are_not_linked(self):
        for path in ("../../../evil", "a](//evil.test)", "a\nb`c", "//evil.test/?x", ""):
            with self.subTest(path=path):
                links = re.findall(r"\]\((\S+)\)", re.sub(r"\\.", "", self.render(file=path)))
                for link in links:
                    self.assertTrue(link.startswith("https://github.com/me/app/blob/abc123/"))
                    self.assertNotIn("..", link)

    def test_long_diffs_and_answers_are_cut(self):
        self.diff = "x" * 2_000_000
        long = finding(description="*\t" * 3000, title="* " * 500, remediation="@a " * 1000)
        self.answers = {name: [long] * 40 for name in INSIDE}
        self.answers["challenge-review"] = {"removed": [{"from": list(range(1, 91)), "reason": "* " * 1500}]}
        for verdict in (self.answers["challenge-review"], {"kept": []}):
            self.requests, self.sessions = [], []
            self.answers["challenge-review"] = verdict
            self.assertFalse(self.run_job())
            self.assertLess(len(self.comment()), 65_536)
            self.assertIn("cut off to fit", self.comment())
        self.assertIn("only the start of it was reviewed", self.comment())
        for name, prompt in self.prompts().items():
            self.assertIn("was cut off here", prompt)
            self.assertLess(len(prompt), self.job.MAX_DIFF + (2000 if name in INSIDE else 800_000))

    def test_a_failed_review_says_so_and_does_not_stop_the_next(self):
        self.broken = AGENTS
        self.pulls = [pull(1), pull(2)]
        self.assertTrue(self.run_job())
        comments = self.sent("POST", "/comments")
        self.assertEqual(len(comments), 2)
        self.assertTrue(all("did not finish" in body["body"] for body in comments))
        self.assertEqual(self.deleted(), [])

    def test_only_a_complete_review_without_serious_problems_passes_the_check(self):
        stranger = [pull(head="stranger/app")]
        dismissed = {"removed": [{"from": [1], "reason": "Handled."}]}
        all_dismissed = {"removed": [{"from": list(range(1, 31)), "reason": "Handled."}]}
        mild = [finding(severity="low")]
        for name, changes, expected in (
            ("clean", {}, "success"),
            ("critical", {"answers": {"security-review": [finding(severity="critical")]}}, "failure"),
            ("high", {"answers": {"security-review": [finding(severity="high")]}}, "failure"),
            ("medium", {"answers": {"security-review": [finding(severity="medium")]}}, "success"),
            ("low", {"answers": {"security-review": [finding(severity="low")]}}, "success"),
            ("unknown", {"answers": {"security-review": [finding(severity="Blocker")]}}, "failure"),
            (
                "mild and serious",
                {"answers": {"security-review": [finding(severity="low"), finding()]}},
                "failure",
            ),
            (
                "mild but incomplete",
                {"answers": {"security-review": [finding(severity="low")]}, "broken": ("intent-review",)},
                "action_required",
            ),
            (
                "mild from outside",
                {"pulls": stranger, "answers": {"outside-pr-review": [finding(severity="low")]}},
                "action_required",
            ),
            (
                "high, dismissed",
                {"answers": {"security-review": [finding()], "challenge-review": dismissed}},
                "action_required",
            ),
            (
                "medium, dismissed",
                {
                    "answers": {
                        "security-review": [finding(severity="medium")],
                        "challenge-review": dismissed,
                    }
                },
                "success",
            ),
            *(
                (
                    f"{before} to {after}",
                    {
                        "answers": {
                            "security-review": [finding(severity=before)],
                            "challenge-review": {"kept": [{"from": [1], "severity": after}]},
                        }
                    },
                    expected,
                )
                for before, after, expected in (
                    ("critical", "high", "failure"),
                    ("critical", "medium", "action_required"),
                    ("critical", "low", "action_required"),
                    ("high", "medium", "success"),
                    ("high", "low", "action_required"),
                    ("medium", "low", "success"),
                )
            ),
            ("one reviewer failed", {"broken": ("intent-review",)}, "action_required"),
            ("all failed", {"broken": AGENTS}, "action_required"),
            ("cut short", {"diff": "x" * 400_000}, "action_required"),
            ("binary", {"diff": "+ a\nBinary files /dev/null and b/tool differ\n"}, "action_required"),
            ("about binaries", {"diff": "+Binary files a and b differ\n"}, "success"),
            (
                "31 serious, 30 dismissed",
                {"answers": {"security-review": [finding()] * 31, "challenge-review": all_dismissed}},
                "action_required",
            ),
            (
                "31 mild, 30 dismissed",
                {"answers": {"security-review": mild * 31, "challenge-review": all_dismissed}},
                "success",
            ),
            ("outside", {"pulls": stranger}, "action_required"),
            (
                "outside problem",
                {"pulls": stranger, "answers": {"outside-pr-review": [finding()]}},
                "failure",
            ),
        ):
            with self.subTest(name):
                self.setUp()
                for field, value in changes.items():
                    setattr(self, field, value)
                self.run_job()
                self.assertEqual(self.check(), ("abc123", expected))

    def test_the_check_goes_on_the_commit_that_was_reviewed(self):
        self.pushed = {"head": {"repo": {"full_name": "me/app"}, "ref": "b", "sha": "def456"}}
        self.answers["security-review"] = [finding()]
        self.run_job()
        self.assertEqual(self.check(), ("def456", "failure"))
        self.assertIn("/blob/def456/", self.comment())
        # Also when the review fails.
        self.requests, self.sessions, self.broken = [], [], AGENTS
        self.run_job()
        self.assertEqual(self.check(), ("def456", "action_required"))

    def test_a_change_while_the_diff_is_read_stops_the_review(self):
        for late in (
            {"head": {"repo": {"full_name": "me/app"}, "ref": "b", "sha": "def456"}},
            {"base": {"repo": {"default_branch": "main"}, "ref": "other"}},
        ):
            with self.subTest(late):
                self.setUp()
                self.pushed_late = late
                self.assertTrue(self.run_job())
                self.assertEqual(self.sessions, [])
                self.assertEqual(self.check(), ("abc123", "action_required"))

    def test_a_check_that_cannot_be_finished_fails_the_job_but_keeps_the_comment(self):
        self.checks_down = "PATCH"
        self.assertTrue(self.run_job())
        self.assertIn("**No problems found.**", self.comment())
        self.assertIn("was not finished", self.log.getvalue())

    def test_no_review_without_a_check(self):
        self.checks_down = "POST"
        self.assertTrue(self.run_job())
        self.assertEqual(self.sessions, [])
        self.assertIn("did not finish", self.comment())

    def test_a_refused_comment_never_leaves_a_pass_or_stops_the_next_review(self):
        self.comments_down = True
        self.assertTrue(self.run_job())
        self.assertEqual(self.check(), ("abc123", "action_required"))
        self.setUp()
        self.comments_down, self.pulls = True, [pull(1), pull(2)]
        self.assertTrue(self.run_job())
        self.assertEqual(len(self.sessions), 2 * len(INSIDE))

    def test_only_this_jobs_day_old_sessions_are_cleaned_up(self):
        now = self.job.time.time()
        self.pulls = []
        self.sessions = ["old", "new", "other", "nameless"]
        self.old = [
            {"id": "s1", "agent_name": "intent-review", "created_at": now - 25 * 3600},
            {"id": "s2", "agent_name": "intent-review", "created_at": now - 23 * 3600},
            {"id": "s3", "agent_name": "nightly-report", "created_at": now - 99 * 3600},
            {"id": "s4", "agent_name": None, "created_at": now - 99 * 3600},
        ]
        self.assertFalse(self.run_job())
        self.assertEqual(self.deleted(), ["old"])

    def test_a_failed_clean_up_does_not_stop_the_review(self):
        self.old = [{"id": "s1"}]
        self.assertTrue(self.run_job())
        self.assertIn("No problems found", self.comment())

    def test_code_fences_do_not_turn_text_into_a_code_block(self):
        for text in ("``` ``` ``` ``` Breaks", "` ` ` ` ` ` ` ` Breaks", "``````` ``` `` `` `` x"):
            with self.subTest(text):
                self.assertNotRegex(self.job.markdown(text), r"^\s|  ")

    def test_the_label_goes_and_the_check_appears_before_the_review_starts(self):
        self.run_job()
        calls = [(method, path) for method, path, _ in self.requests]
        label = calls.index(("DELETE", "/gh/repos/me/app/issues/1/labels/agent-review"))
        check = calls.index(("POST", "/gh/repos/me/app/check-runs"))
        self.assertLess(label, check)
        self.assertLess(check, calls.index(("POST", "/om/v1/sessions")))


if __name__ == "__main__":
    unittest.main()
