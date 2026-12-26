#!/usr/bin/env python3
"""
Builds the static GitHub Pages Routine Store catalog (index.json, routines/*.json, comments/*.json),
syncs per-routine GitHub Issues for ratings & comments, and processes approved routine submissions.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request

REPO = os.environ.get("GITHUB_REPOSITORY", "djjproject/a11ymcp-routines")
TOKEN = os.environ.get("GH_TOKEN", "")
ROUTINES_DIR = "routines"

TOOL_CALL_RE = re.compile(r"""call\s*\(\s*['"]([a-zA-Z0-9_]+)['"]""")
RATING_TAG_RE = re.compile(r"""\[rating\s*:\s*([1-5])\]""", re.IGNORECASE)
JSON_FENCE_RE = re.compile(r"""```(?:json)?\s*(\{.*?\})\s*```""", re.DOTALL)

RISK_MAP = {
    "shizuku_exec": "shell",
    "a11y_send_sms": "sms",
    "a11y_make_call": "call",
    "a11y_http_request": "network",
    "a11y_write_file": "file",
}


def gh_api(method, path, body=None):
    url = f"https://api.github.com{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "a11ymcp-routine-store-builder",
    }
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"GitHub API {method} {path} failed ({e.code}): {err_body}", file=sys.stderr)
        raise


def ensure_label(name, color, description):
    if not TOKEN:
        return
    try:
        gh_api("POST", f"/repos/{REPO}/labels", {
            "name": name,
            "color": color,
            "description": description,
        })
    except urllib.error.HTTPError as e:
        if e.code != 422:
            raise


def sanitize_id(raw_id):
    clean = re.sub(r"[^a-zA-Z0-9_-]", "_", (raw_id or "").strip().lower())
    return clean[:64].strip("_")


def extract_tools_and_risks(code):
    tools = sorted(set(TOOL_CALL_RE.findall(code or "")))
    risks = sorted({RISK_MAP[t] for t in tools if t in RISK_MAP})
    return tools, risks


def approve_submission_issue(issue_number):
    issue = gh_api("GET", f"/repos/{REPO}/issues/{issue_number}")
    body = issue.get("body") or ""
    author = (issue.get("user") or {}).get("login") or "community"
    m = JSON_FENCE_RE.search(body)
    if not m:
        raise SystemExit(f"No JSON code block found in issue #{issue_number}")
    obj = json.loads(m.group(1))
    rid = sanitize_id(obj.get("id") or f"routine_{issue_number}")
    name = (obj.get("name") or "").strip()
    code = (obj.get("code") or "").strip()
    if not rid or not name or not code:
        raise SystemExit(f"Missing required fields (id/name/code) in issue #{issue_number}")

    os.makedirs(ROUTINES_DIR, exist_ok=True)
    out_path = os.path.join(ROUTINES_DIR, f"{rid}.json")
    prev_ver = 0
    prev_author = ""
    if os.path.exists(out_path):
        try:
            with open(out_path, "r", encoding="utf-8") as f:
                prev_obj = json.load(f)
                prev_ver = int(prev_obj.get("store_version", 1))
                prev_author = (prev_obj.get("author") or "").strip()
        except Exception:
            prev_ver = 1

    # Always trust GitHub-authenticated issue author to prevent author spoofing
    verified_author = prev_author if prev_author else author
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    normalized = {
        "id": rid,
        "name": name,
        "description": (obj.get("description") or "").strip(),
        "author": verified_author,
        "category": (obj.get("category") or "general").strip(),
        "target_package": (obj.get("target_package") or "").strip(),
        "display_mode": (obj.get("display_mode") or "default").strip(),
        "timeout_sec": int(obj.get("timeout_sec") or 0),
        "tags": [str(t).strip() for t in (obj.get("tags") or []) if str(t).strip()][:10],
        "store_version": max(prev_ver + 1, int(obj.get("store_version") or 1)),
        "updated_at": now_iso,
        "code": code,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(normalized, f, ensure_ascii=False, indent=2)
        f.write("\n")

    gh_api("POST", f"/repos/{REPO}/issues/{issue_number}/comments", {
        "body": f"승인되어 스토어 카탈로그(`routines/{rid}.json`, v{normalized['store_version']})에 등록되었습니다!"
    })
    gh_api("PATCH", f"/repos/{REPO}/issues/{issue_number}", {"state": "closed"})


def process_delete_issue(issue_number):
    issue = gh_api("GET", f"/repos/{REPO}/issues/{issue_number}")
    title = (issue.get("title") or "").strip()
    requester = ((issue.get("user") or {}).get("login") or "").strip()
    m = re.match(r"^\[Delete\]\s+([a-zA-Z0-9_-]+)", title)
    if not m:
        print(f"Issue #{issue_number} is not a valid [Delete] request.")
        return
    rid = sanitize_id(m.group(1))
    out_path = os.path.join(ROUTINES_DIR, f"{rid}.json")
    if not os.path.exists(out_path):
        gh_api("POST", f"/repos/{REPO}/issues/{issue_number}/comments", {
            "body": f"이미 삭제되었거나 존재하지 않는 루틴입니다 (`{rid}`)."
        })
        gh_api("PATCH", f"/repos/{REPO}/issues/{issue_number}", {"state": "closed"})
        return

    with open(out_path, "r", encoding="utf-8") as f:
        existing = json.load(f)
    existing_author = (existing.get("author") or "").strip()
    repo_owner = REPO.split("/")[0].strip().lower() if "/" in REPO else ""

    if not requester or (requester.lower() != existing_author.lower() and requester.lower() != repo_owner):
        gh_api("POST", f"/repos/{REPO}/issues/{issue_number}/comments", {
            "body": f"거부됨: 작성자(`@{existing_author}`) 본인만 이 루틴을 삭제할 수 있습니다. (요청자: `@{requester}`)"
        })
        gh_api("PATCH", f"/repos/{REPO}/issues/{issue_number}", {"state": "closed"})
        return

    os.remove(out_path)
    issues_by_rid = load_discussion_issues()
    disc = issues_by_rid.get(rid)
    if disc and disc.get("number"):
        try:
            gh_api("POST", f"/repos/{REPO}/issues/{disc['number']}/comments", {
                "body": f"작성자(`@{requester}`) 요청으로 스토어에서 삭제되어 토론 스레드를 종료합니다."
            })
            gh_api("PATCH", f"/repos/{REPO}/issues/{disc['number']}", {"state": "closed"})
        except Exception as e:
            print(f"Warn: failed to close discussion issue: {e}")

    gh_api("POST", f"/repos/{REPO}/issues/{issue_number}/comments", {
        "body": f"작성자(`@{requester}`) 본인 확인 완료 — `routines/{rid}.json`이 스토어에서 삭제되었습니다."
    })
    gh_api("PATCH", f"/repos/{REPO}/issues/{issue_number}", {"state": "closed"})


VALID_CATEGORIES = {"none", "finance", "shopping", "voucher", "utility", "notification", "system", "tutorial", "general"}


def process_category_issue(issue_number):
    issue = gh_api("GET", f"/repos/{REPO}/issues/{issue_number}")
    title = (issue.get("title") or "").strip()
    requester = ((issue.get("user") or {}).get("login") or "").strip()
    m = re.match(r"^\[Category\]\s+([a-zA-Z0-9_-]+)\s+([a-zA-Z0-9_-]+)", title)
    if not m:
        print(f"Issue #{issue_number} is not a valid [Category] request.")
        return
    rid = sanitize_id(m.group(1))
    new_cat = m.group(2).strip().lower()
    if new_cat not in VALID_CATEGORIES:
        new_cat = "general"

    out_path = os.path.join(ROUTINES_DIR, f"{rid}.json")
    if not os.path.exists(out_path):
        gh_api("POST", f"/repos/{REPO}/issues/{issue_number}/comments", {
            "body": f"존재하지 않는 루틴입니다 (`{rid}`)."
        })
        gh_api("PATCH", f"/repos/{REPO}/issues/{issue_number}", {"state": "closed"})
        return

    with open(out_path, "r", encoding="utf-8") as f:
        existing = json.load(f)
    existing_author = (existing.get("author") or "").strip()
    repo_owner = REPO.split("/")[0].strip().lower() if "/" in REPO else ""

    if not requester or (requester.lower() != existing_author.lower() and requester.lower() != repo_owner):
        gh_api("POST", f"/repos/{REPO}/issues/{issue_number}/comments", {
            "body": f"거부됨: 작성자(`@{existing_author}`) 본인만 카테고리를 수정할 수 있습니다. (요청자: `@{requester}`)"
        })
        gh_api("PATCH", f"/repos/{REPO}/issues/{issue_number}", {"state": "closed"})
        return

    existing["category"] = new_cat
    existing["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)
        f.write("\n")

    gh_api("POST", f"/repos/{REPO}/issues/{issue_number}/comments", {
        "body": f"작성자(`@{requester}`) 본인 확인 완료 — 카테고리가 `{new_cat}`(으)로 변경되었습니다."
    })
    gh_api("PATCH", f"/repos/{REPO}/issues/{issue_number}", {"state": "closed"})


def load_discussion_issues():
    issues_by_rid = {}
    if not TOKEN:
        return issues_by_rid
    page = 1
    while True:
        batch = gh_api("GET", f"/repos/{REPO}/issues?labels=routine-discussion&state=open&per_page=100&page={page}")
        if not batch:
            break
        for it in batch:
            title = it.get("title") or ""
            m = re.match(r"^\[Store\]\s+([a-zA-Z0-9_-]+)", title)
            if m:
                issues_by_rid[m.group(1)] = it
        if len(batch) < 100:
            break
        page += 1
    return issues_by_rid


def ensure_discussion_issue(rid, routine, issues_by_rid):
    if rid in issues_by_rid:
        return issues_by_rid[rid]
    if not TOKEN:
        return None
    ensure_label("routine-discussion", "1d76db", "Routine Store rating & comment thread")
    ensure_label("routine-submission", "0e8a16", "User-submitted routine awaiting review")
    ensure_label("approved", "5319e7", "Approved for Routine Store publication")
    created = gh_api("POST", f"/repos/{REPO}/issues", {
        "title": f"[Store] {rid} — {routine.get('name', rid)}",
        "body": (
            f"### {routine.get('name', rid)}\n\n"
            f"{routine.get('description', '')}\n\n"
            f"- **ID**: `{rid}`\n"
            f"- **작성자**: @{routine.get('author', 'community')}\n\n"
            "이 이슈는 A11yMCP 앱 내 루틴 스토어의 **별점(`[rating:1]`~`[rating:5]`) 및 댓글** 전용 스레드입니다."
        ),
        "labels": ["routine-discussion"],
    })
    issues_by_rid[rid] = created
    return created


def fetch_comments_and_ratings(issue_number):
    if not TOKEN or not issue_number:
        return [], 0.0, 0
    raw_comments = []
    page = 1
    while True:
        batch = gh_api("GET", f"/repos/{REPO}/issues/{issue_number}/comments?per_page=100&page={page}")
        if not batch:
            break
        raw_comments.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    user_latest_rating = {}
    cleaned = []
    for c in raw_comments:
        user = (c.get("user") or {}).get("login") or "anonymous"
        if user.endswith("[bot]"):
            continue
        body = (c.get("body") or "").strip()
        if not body:
            continue
        rating = 0
        m = RATING_TAG_RE.search(body)
        if m:
            rating = int(m.group(1))
            user_latest_rating[user] = rating
            body = RATING_TAG_RE.sub("", body).strip()
        cleaned.append({
            "id": c.get("id", 0),
            "author": user,
            "rating": rating,
            "body": body[:1000],
            "created_at": c.get("created_at", ""),
            "updated_at": c.get("updated_at", ""),
        })

    rating_count = len(user_latest_rating)
    avg_rating = round(sum(user_latest_rating.values()) / rating_count, 2) if rating_count > 0 else 0.0
    # Newest first for app UI
    cleaned.reverse()
    return cleaned, avg_rating, rating_count


def build_site(site_dir):
    if os.path.exists(site_dir):
        shutil.rmtree(site_dir)
    os.makedirs(os.path.join(site_dir, "routines"), exist_ok=True)
    os.makedirs(os.path.join(site_dir, "comments"), exist_ok=True)

    issues_by_rid = load_discussion_issues()
    items = []
    if os.path.isdir(ROUTINES_DIR):
        for fname in sorted(os.listdir(ROUTINES_DIR)):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(ROUTINES_DIR, fname)
            with open(fpath, "r", encoding="utf-8") as f:
                r = json.load(f)
            rid = sanitize_id(r.get("id") or os.path.splitext(fname)[0])
            code = r.get("code") or ""
            tools, risks = extract_tools_and_risks(code)
            raw_out = json.dumps(r, ensure_ascii=False, indent=2)
            sha256 = hashlib.sha256(raw_out.encode("utf-8")).hexdigest()

            out_routine_path = os.path.join(site_dir, "routines", f"{rid}.json")
            with open(out_routine_path, "w", encoding="utf-8") as f:
                f.write(raw_out)

            issue = ensure_discussion_issue(rid, r, issues_by_rid)
            issue_num = issue.get("number", 0) if issue else 0
            comments, avg_rating, rating_count = fetch_comments_and_ratings(issue_num)
            with open(os.path.join(site_dir, "comments", f"{rid}.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "id": rid,
                    "issue_number": issue_num,
                    "avg_rating": avg_rating,
                    "rating_count": rating_count,
                    "comment_count": len(comments),
                    "comments": comments,
                }, f, ensure_ascii=False, indent=2)

            items.append({
                "id": rid,
                "name": r.get("name", rid),
                "description": r.get("description", ""),
                "author": r.get("author", "djjproject"),
                "category": r.get("category", "general"),
                "target_package": r.get("target_package", ""),
                "display_mode": r.get("display_mode", "default"),
                "timeout_sec": int(r.get("timeout_sec") or 0),
                "tags": r.get("tags") or [],
                "store_version": int(r.get("store_version") or 1),
                "updated_at": r.get("updated_at", ""),
                "used_tools": tools,
                "risk_flags": risks,
                "sha256": sha256,
                "routine_path": f"routines/{rid}.json",
                "comments_path": f"comments/{rid}.json",
                "issue_number": issue_num,
                "avg_rating": avg_rating,
                "rating_count": rating_count,
                "comment_count": len(comments),
            })

    items.sort(key=lambda x: (-x["avg_rating"], -x["rating_count"], x["name"]))
    catalog = {
        "schema_version": 1,
        "repo": REPO,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(items),
        "routines": items,
    }
    with open(os.path.join(site_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    with open(os.path.join(site_dir, ".nojekyll"), "w", encoding="utf-8") as f:
        f.write("")
    print(f"Built Routine Store catalog with {len(items)} routine(s) in {site_dir}/")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--approve-issue", type=int, default=0)
    p.add_argument("--delete-issue", type=int, default=0)
    p.add_argument("--category-issue", type=int, default=0)
    p.add_argument("--build-site", default="")
    args = p.parse_args()
    if args.approve_issue > 0:
        approve_submission_issue(args.approve_issue)
    if args.delete_issue > 0:
        process_delete_issue(args.delete_issue)
    if args.category_issue > 0:
        process_category_issue(args.category_issue)
    if args.build_site:
        build_site(args.build_site)


if __name__ == "__main__":
    main()
