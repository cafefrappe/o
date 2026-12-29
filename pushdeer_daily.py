"""Send at most one Oracle VPS PushDeer request per Beijing calendar day.

Only non-sensitive date/status/run identifiers are written to the repository.
Network uncertainty, missing/corrupt ledger, and conditional-write failures
are deliberately fail-closed; no fallback endpoint or automatic resend.
"""
import base64
import json
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
LEDGER = "data/pushdeer-delivery.json"
PUSHDEER = "https://api2.pushdeer.com/message/push"
STATES = {"migration_hold", "pending", "sent", "rejected"}
MAX_DESCRIPTION_BYTES = 3500


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_json(url, headers=None, data=None, method=None):
    req = Request(url, headers=headers or {}, data=data, method=method)
    with build_opener(NoRedirect()).open(req, timeout=40) as response:
        # Bounded, complete response required; a malformed/uncertain response
        # must never initiate another PushDeer request.
        raw = response.read(131073)
        if len(raw) > 131072:
            raise ValueError("Response exceeds bound")
        return response.status, json.loads(raw)


def canonical_day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("Invalid ledger calendar date")
    return value


def validate(record):
    if not isinstance(record, dict) or set(record) != {"date", "status", "run"}:
        raise ValueError("Invalid ledger shape")
    canonical_day(record["date"])
    if record["status"] not in STATES or not isinstance(record["run"], str) or not record["run"]:
        raise ValueError("Invalid ledger fields")


class Repository:
    def __init__(self, repository, branch, token):
        if repository != "cafefrappe/o" or not branch or not token:
            raise ValueError("Missing or unexpected repository authorization")
        self.url = "https://api.github.com/repos/" + repository + "/contents/" + LEDGER
        self.branch = branch
        self.headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def read(self):
        status, obj = request_json(self.url + "?" + urlencode({"ref": self.branch}), self.headers)
        if status != 200 or obj.get("encoding") != "base64":
            raise ValueError("Ledger not returned")
        sha = obj["sha"]
        if not isinstance(sha, str) or len(sha) != 40 or any(ch not in "0123456789abcdef" for ch in sha):
            raise ValueError("Invalid ledger blob SHA")
        record = json.loads(base64.b64decode("".join(obj["content"].split()), validate=True))
        validate(record)
        return record, sha

    def write(self, record, previous_sha):
        validate(record)
        if not previous_sha:
            raise ValueError("Migration ledger must already exist")
        content = json.dumps(record, sort_keys=True, indent=2) + "\n"
        body = {
            "message": "Record Oracle VPS daily notification " + record["date"] + " " + record["status"],
            "branch": self.branch,
            "sha": previous_sha,
            "content": base64.b64encode(content.encode()).decode(),
        }
        status, obj = request_json(self.url, self.headers, json.dumps(body).encode(), "PUT")
        if status != 200:
            raise ValueError("Ledger update not confirmed")
        sha = obj["content"]["sha"]
        if not isinstance(sha, str) or len(sha) != 40:
            raise ValueError("Ledger update receipt missing SHA")
        return sha


def bounded_description(description):
    raw = description.encode("utf-8")
    if len(raw) <= MAX_DESCRIPTION_BYTES:
        return description
    suffix = "\n…(已截断)"
    prefix_bytes = MAX_DESCRIPTION_BYTES - len(suffix.encode("utf-8"))
    # raw is valid UTF-8, so only an incomplete last code point is ignored.
    return raw[:prefix_bytes].decode("utf-8", errors="ignore") + suffix


def deliver(key, title, description):
    payload = urlencode({"pushkey": key, "text": title, "desp": description}).encode()
    status, response = request_json(
        PUSHDEER,
        {"Content-Type": "application/x-www-form-urlencoded"},
        payload,
        "POST",
    )
    if not isinstance(response, dict) or not (200 <= status < 300):
        raise ValueError("Unconfirmed PushDeer response")
    code = response.get("code")
    content = response.get("content")
    results = content.get("result") if isinstance(content, dict) else None
    # Same acceptance structure already used by Korea investor-flow workflow.
    if type(code) is int and code == 0 and isinstance(results, list) and results:
        return "sent"
    if type(code) is int and code != 0:
        return "rejected"
    raise ValueError("Unconfirmed PushDeer response")


def run(repo, key, title, description, run_id, now):
    current = now().astimezone(BEIJING)
    day = current.date().isoformat()
    record, sha = repo.read()
    if record["date"] > day:
        raise ValueError("Ledger date is ahead of current Beijing date")
    if record["date"] == day:
        print(f"{day}: {record['status']}; daily repeat suppressed", flush=True)
        return 0
    # If GitHub delayed a run near midnight, do not create an ambiguous
    # cross-day send. Next day's run remains eligible.
    if current.time() >= time(23, 55):
        print(f"{day}: too close to Beijing midnight; skipped", flush=True)
        return 0
    pending = {"date": day, "status": "pending", "run": run_id}
    pending_sha = repo.write(pending, sha)
    observed, observed_sha = repo.read()
    if observed != pending or observed_sha != pending_sha:
        raise ValueError("Pending ledger write not independently confirmed")
    current = now().astimezone(BEIJING)
    if current.date().isoformat() != day or current.time() >= time(23, 55):
        print(f"{day}: crossed send window after reservation; pending retained", flush=True)
        return 1
    # Any exception here may mean the provider received the request. Keep
    # pending and fail once; a rerun or a later trigger on the same day skips.
    status = deliver(key, title, description)
    terminal = dict(pending, status=status)
    terminal_sha = repo.write(terminal, pending_sha)
    observed, observed_sha = repo.read()
    if observed != terminal or observed_sha != terminal_sha:
        raise ValueError("Terminal ledger write not independently confirmed")
    print(f"{day}: {status}; no further attempt today", flush=True)
    return 0 if status == "sent" else 1


def main(argv=None, now=None):
    if argv is None:
        argv = sys.argv[1:]
    if now is None:
        now = lambda: datetime.now(BEIJING)
    try:
        if len(argv) != 2:
            raise ValueError("Expected title and description files")
        title, description = (Path(p).read_text(encoding="utf-8") for p in argv)
        if not title.strip() or not description.strip():
            raise ValueError("Collector returned incomplete status")
        description = bounded_description(description)
        mode = os.environ.get("DAILY_MODE", "verify")
        if mode == "verify":
            print("Collector output validated; no push request or ledger write", flush=True)
            return 0
        if mode != "send":
            raise ValueError("Unknown notification mode")
        branch = os.environ["GH_BRANCH"]
        if os.environ["GITHUB_REF_NAME"] != branch:
            raise ValueError("Notification must use the default branch")
        key = os.environ["PUSHDEER_KEY"]
        if not key:
            raise ValueError("Missing PushDeer key")
        run_id = os.environ["GITHUB_RUN_ID"] + "/" + os.environ["GITHUB_RUN_ATTEMPT"]
        repo = Repository(os.environ["GH_REPOSITORY"], branch, os.environ["GH_TOKEN"])
        return run(repo, key, title, description, run_id, now)
    except Exception as exc:
        # Never print URL, body, headers, private status or credential values.
        print(f"Daily notification stopped safely ({type(exc).__name__}); no automatic resend", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
