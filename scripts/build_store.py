#!/usr/bin/env python3
"""
Builds the static GitHub Pages Routine Store catalog (index.json, routines/*.json, comments/*.json),
syncs per-routine GitHub Issues for ratings & comments, and processes approved routine submissions.
"""
import argparse
import datetime
import hashlib
import html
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
    if isinstance(obj.get("scheduled_tasks"), list) and obj.get("scheduled_tasks"):
        normalized["scheduled_tasks"] = obj["scheduled_tasks"][:20]
    if isinstance(obj.get("notification_triggers"), list) and obj.get("notification_triggers"):
        normalized["notification_triggers"] = obj["notification_triggers"][:20]
    if (obj.get("forked_from") or "").strip():
        normalized["forked_from"] = sanitize_id(obj.get("forked_from"))
    if (obj.get("forked_from_author") or "").strip():
        normalized["forked_from_author"] = (obj.get("forked_from_author") or "").strip()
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


VALID_CATEGORIES = {"general", "finance", "shopping", "voucher", "utility", "notification", "system", "tutorial"}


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


CATEGORY_KO = {
    "none": "미지정",
    "finance": "금융·결제",
    "shopping": "쇼핑·혜택",
    "voucher": "상품권·쿠폰",
    "utility": "도구·유틸",
    "notification": "알림·소통",
    "system": "시스템·보안",
    "tutorial": "예제·튜토리얼",
    "general": "기타",
}


def render_og_card(out_png_path, item):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return False

    W, H = 1200, 630
    img = Image.new("RGB", (W, H), (11, 18, 32))
    draw = ImageDraw.Draw(img)

    # Subtle vertical gradient
    for y in range(H):
        t = y / float(H)
        r = int(11 + 8 * t)
        g = int(18 + 14 * t)
        b = int(32 + 24 * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    # Accent glow bars
    draw.rectangle([0, 0, W, 10], fill=(56, 189, 248))
    draw.rounded_rectangle([54, 52, W - 54, H - 52], radius=28, fill=(19, 28, 46), outline=(44, 62, 92), width=2)

    def load_font(size, bold=True):
        candidates = [
            "/usr/share/fonts/truetype/nanum/NanumSquareB.ttf" if bold else "/usr/share/fonts/truetype/nanum/NanumSquareR.ttf",
            "/usr/share/fonts/truetype/nanum/NanumBarunGothicBold.ttf" if bold else "/usr/share/fonts/truetype/nanum/NanumBarunGothic.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
        for p in candidates:
            if os.path.exists(p):
                try:
                    return ImageFont.truetype(p, size)
                except Exception:
                    pass
        return ImageFont.load_default()

    f_brand = load_font(28, True)
    f_badge = load_font(24, True)
    f_title = load_font(54, True)
    f_desc = load_font(30, False)
    f_meta = load_font(26, False)

    # Strip non-BMP emoji characters that bitmap fonts can't render
    def clean_txt(s):
        return "".join(ch for ch in (s or "") if ord(ch) < 0x10000).strip()

    # Header brand + category pill
    draw.text((100, 96), "A11yMCP Routine Store", fill=(56, 189, 248), font=f_brand)
    cat_label = CATEGORY_KO.get((item.get("category") or "none").lower(), "기타")
    pill_x1 = W - 100
    bbox = draw.textbbox((0, 0), cat_label, font=f_badge)
    pw = (bbox[2] - bbox[0]) + 44
    draw.rounded_rectangle([pill_x1 - pw, 88, pill_x1, 138], radius=24, fill=(24, 54, 82), outline=(56, 189, 248), width=2)
    draw.text((pill_x1 - pw + 22, 100), cat_label, fill=(186, 230, 253), font=f_badge)

    # Title (up to 2 lines)
    title = clean_txt(item.get("name") or item.get("id"))
    if len(title) > 22:
        t1, t2 = title[:22], title[22:44] + ("…" if len(title) > 44 else "")
        draw.text((100, 188), t1, fill=(248, 250, 252), font=f_title)
        draw.text((100, 256), t2, fill=(248, 250, 252), font=f_title)
        desc_y = 342
    else:
        draw.text((100, 204), title, fill=(248, 250, 252), font=f_title)
        desc_y = 304

    # Description (up to 2 lines)
    desc = clean_txt((item.get("description") or "A11yMCP 자동화 루틴").replace("\n", " "))
    d1 = desc[:38]
    d2 = (desc[38:74] + ("…" if len(desc) > 74 else "")) if len(desc) > 38 else ""
    draw.text((100, desc_y), d1, fill=(148, 163, 184), font=f_desc)
    if d2:
        draw.text((100, desc_y + 42), d2, fill=(148, 163, 184), font=f_desc)

    # Footer divider + author/version/rating
    draw.line([(100, H - 150), (W - 100, H - 150)], fill=(38, 52, 77), width=2)
    author = clean_txt(item.get("author") or "community")
    ver = int(item.get("store_version") or 1)
    rc = int(item.get("rating_count") or 0)
    ar = float(item.get("avg_rating") or 0.0)
    rating_txt = f"★ {ar:.1f} ({rc})" if rc > 0 else "신규 루틴"
    draw.text((100, H - 122), f"@{author}  ·  v{ver}  ·  {rating_txt}", fill=(203, 213, 225), font=f_meta)
    cta = "앱에서 바로 열기 →"
    cb = draw.textbbox((0, 0), cta, font=f_badge)
    draw.text((W - 100 - (cb[2] - cb[0]), H - 120), cta, fill=(56, 189, 248), font=f_badge)

    img.save(out_png_path, format="PNG", optimize=True)
    return True


def render_store_hero_og(src_hero_path, out_png_path):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return False
    if not os.path.exists(src_hero_path):
        return False
    try:
        W, H = 1200, 630
        base = Image.open(src_hero_path).convert("RGBA")
        bw, bh = base.size
        scale = max(W / float(bw), H / float(bh))
        nw, nh = int(bw * scale), int(bh * scale)
        base = base.resize((nw, nh), Image.LANCZOS)
        left = (nw - W) // 2
        top = (nh - H) // 2
        base = base.crop((left, top, left + W, top + H))

        overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        # Subtle bottom vignette for crisp badge readability
        for y in range(H - 180, H):
            alpha = int(165 * ((y - (H - 180)) / 180.0))
            odraw.line([(0, y), (W, y)], fill=(8, 15, 28, alpha))
        odraw.rectangle([0, 0, W, 8], fill=(56, 189, 248, 255))

        # Sleek frosted pill badge at bottom-right: "✦ Routine Store"
        font = None
        for p in ("/usr/share/fonts/truetype/nanum/NanumSquareB.ttf",
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
            if os.path.exists(p):
                try:
                    font = ImageFont.truetype(p, 38)
                    break
                except Exception:
                    pass
        if font is None:
            font = ImageFont.load_default()
        label = "Routine Store"
        bb = odraw.textbbox((0, 0), label, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        pad_x, pad_y = 34, 18
        rx2, ry2 = W - 44, H - 38
        rx1, ry1 = rx2 - (tw + pad_x * 2 + 28), ry2 - (th + pad_y * 2)
        odraw.rounded_rectangle([rx1, ry1, rx2, ry2], radius=34, fill=(11, 24, 44, 225), outline=(56, 189, 248, 255), width=3)
        # Cyan glowing dot inside pill
        dot_cx, dot_cy = rx1 + 32, (ry1 + ry2) // 2
        odraw.ellipse([dot_cx - 8, dot_cy - 8, dot_cx + 8, dot_cy + 8], fill=(56, 189, 248, 255))
        odraw.text((rx1 + 54, ry1 + pad_y - 3), label, fill=(240, 249, 255, 255), font=font)

        merged = Image.alpha_composite(base, overlay).convert("RGB")
        merged.save(out_png_path, format="PNG", optimize=True)
        return True
    except Exception:
        return False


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
                "linked_task_count": len(r.get("scheduled_tasks") or []) if isinstance(r.get("scheduled_tasks"), list) else 0,
                "linked_trigger_count": len(r.get("notification_triggers") or []) if isinstance(r.get("notification_triggers"), list) else 0,
                "forked_from": (r.get("forked_from") or "").strip(),
                "forked_from_author": (r.get("forked_from_author") or "").strip(),
            })

    items.sort(key=lambda x: (-x["avg_rating"], -x["rating_count"], x["name"]))
    for it in items:
        rid = it["id"]
        r_dir = os.path.join(site_dir, "r", rid)
        os.makedirs(r_dir, exist_ok=True)
        og_ok = render_og_card(os.path.join(r_dir, "og.png"), it)
        og_img_url = f"https://djjproject.github.io/a11ymcp-routines/r/{rid}/og.png"
        og_img_tags = (
            f'<meta property="og:image" content="{og_img_url}">\n'
            f'<meta property="og:image:width" content="1200">\n'
            f'<meta property="og:image:height" content="630">\n'
            f'<meta name="twitter:card" content="summary_large_image">\n'
            f'<meta name="twitter:image" content="{og_img_url}">'
        ) if og_ok else ""
        esc_name = html.escape(it["name"] or rid)
        esc_desc = html.escape((it["description"] or "A11yMCP 자동화 루틴").replace("\n", " "))
        esc_author = html.escape(it["author"] or "community")
        deep_link = f"a11ymcp://store/routine/{rid}"
        intent_link = f"intent://store/routine/{rid}#Intent;scheme=a11ymcp;package=com.djjproject.a11ymcp;S.browser_fallback_url=https%3A%2F%2Fgithub.com%2Fdjjproject%2Fa11ymcp%2Freleases%2Flatest;end"
        landing = f"""<!doctype html>
<html lang="ko"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc_name} · A11yMCP 루틴 스토어</title>
<meta property="og:title" content="[A11yMCP 루틴] {esc_name}">
<meta property="og:description" content="{esc_desc} (@{esc_author})">
<meta property="og:type" content="website">
{og_img_tags}
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0B1220;color:#F8FAFC;font-family:-apple-system,BlinkMacSystemFont,sans-serif;padding:20px;box-sizing:border-box}}
.card{{max-width:420px;width:100%;background:#131C2E;border:1px solid #26344D;border-radius:18px;padding:24px;text-align:center}}
h1{{font-size:19px;margin:0 0 8px}}
.meta{{font-size:13px;color:#94A3B8;margin-bottom:14px}}
.desc{{font-size:14px;color:#CBD5E1;line-height:1.5;margin-bottom:22px}}
.btn{{display:block;padding:13px 16px;border-radius:999px;text-decoration:none;font-weight:700;font-size:14px;margin-bottom:10px}}
.primary{{background:#38BDF8;color:#082F49}}
.secondary{{background:#1E293B;color:#E2E8F0;border:1px solid #334155}}
</style>
<script>
window.addEventListener('DOMContentLoaded',function(){{
  var isAndroid=/Android/i.test(navigator.userAgent||'');
  if(isAndroid){{ window.location.href={json.dumps(deep_link)}; }}
}});
</script>
</head><body>
<div class="card">
  <h1>{esc_name}</h1>
  <div class="meta">@{esc_author} · v{it['store_version']} · A11yMCP Routine Store</div>
  <div class="desc">{esc_desc}</div>
  <a class="btn primary" href="{deep_link}">A11yMCP 앱에서 열기</a>
  <a class="btn secondary" href="{intent_link}">앱이 안 열리면 여기 클릭 (Android)</a>
  <a class="btn secondary" href="https://github.com/djjproject/a11ymcp/releases/latest">A11yMCP 최신 APK 다운로드</a>
  <a class="btn secondary" href="../../">전체 루틴 스토어 웹에서 보기</a>
</div>
</body></html>
"""
        with open(os.path.join(r_dir, "index.html"), "w", encoding="utf-8") as f:
            f.write(landing)

    catalog = {
        "schema_version": 1,
        "repo": REPO,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(items),
        "routines": items,
    }
    with open(os.path.join(site_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    assets_dir = "assets"
    for fname in ("hero_banner.jpg", "logo.svg"):
        src = os.path.join(assets_dir, fname)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(site_dir, fname))
    render_store_hero_og(os.path.join(assets_dir, "hero_banner.jpg"), os.path.join(site_dir, "og-store.png"))
    with open(os.path.join(site_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(build_web_store_html())
    with open(os.path.join(site_dir, ".nojekyll"), "w", encoding="utf-8") as f:
        f.write("")
    print(f"Built Routine Store catalog with {len(items)} routine(s) in {site_dir}/")


def build_web_store_html():
    return """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>A11yMCP 루틴 스토어</title>
<link rel="icon" type="image/svg+xml" href="logo.svg">
<meta property="og:title" content="A11yMCP 루틴 스토어">
<meta property="og:description" content="A11yMCP 안드로이드 자동화 커뮤니티 루틴 스토어 — 검색, 코드 미리보기, 별점·댓글, 원클릭 앱 설치">
<meta property="og:type" content="website">
<meta property="og:image" content="https://djjproject.github.io/a11ymcp-routines/og-store.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="https://djjproject.github.io/a11ymcp-routines/og-store.png">
<style>
:root{--bg:#0B1220;--surface:#131C2E;--surface2:#1B263B;--outline:#26344D;--text:#F8FAFC;--sub:#94A3B8;--accent:#38BDF8;--accent-fg:#082F49;--warn-bg:#3B2314;--warn-fg:#FDBA74}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;line-height:1.5}
a{color:var(--accent);text-decoration:none}
.wrap{max-width:980px;margin:0 auto;padding:20px 16px 64px}
header{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;margin-bottom:14px}
.brand h1{margin:0;font-size:20px;display:flex;align-items:center;gap:10px}
.brand img.logo{width:30px;height:30px;border-radius:8px}
.hero{display:grid;grid-template-columns:1.15fr 1fr;gap:16px;align-items:center;background:linear-gradient(135deg,#131C2E,#0F1A2E);border:1px solid var(--outline);border-radius:18px;padding:18px;margin-bottom:16px}
.hero-kicker{display:inline-flex;align-items:center;gap:7px;padding:4px 12px;border-radius:999px;font-size:12px;font-weight:700;letter-spacing:.03em;color:#BAE6FD;background:rgba(56,189,248,.12);border:1px solid rgba(56,189,248,.4);margin-bottom:10px}
.hero-kicker .dot{width:7px;height:7px;border-radius:50%;background:#38BDF8;box-shadow:0 0 10px #38BDF8}
.hero h2{margin:0 0 8px;font-size:22px;line-height:1.3}
.hero p{margin:0 0 14px;font-size:13.5px;color:var(--sub);line-height:1.55}
.hero-media{position:relative;border-radius:12px;overflow:hidden;border:1px solid #26344D}
.hero-img{width:100%;height:auto;display:block;object-fit:cover}
.hero-badge{position:absolute;right:10px;bottom:10px;display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border-radius:999px;background:rgba(11,24,44,.84);backdrop-filter:blur(8px);border:1px solid rgba(56,189,248,.65);color:#F0F9FF;font-size:12px;font-weight:700;box-shadow:0 6px 20px rgba(0,0,0,.45)}
.hero-badge .dot{width:7px;height:7px;border-radius:50%;background:#38BDF8;box-shadow:0 0 8px #38BDF8}
@media(max-width:720px){.hero{grid-template-columns:1fr}}
.hdr-links{display:flex;gap:8px;flex-wrap:wrap}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:8px 14px;border-radius:999px;font-size:13px;font-weight:700;cursor:pointer;border:1px solid var(--outline);background:var(--surface2);color:var(--text);transition:.15s}
.btn:hover{border-color:var(--accent)}
.btn.primary{background:var(--accent);color:var(--accent-fg);border-color:transparent}
.btn.sm{padding:6px 12px;font-size:12px}
.panel{background:var(--surface);border:1px solid var(--outline);border-radius:16px;padding:14px;margin-bottom:16px}
.search-row{display:flex;gap:8px}
.search-row input{flex:1;background:var(--surface2);border:1px solid var(--outline);border-radius:12px;padding:10px 14px;color:var(--text);font-size:14px;outline:none}
.search-row input:focus{border-color:var(--accent)}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.chip{padding:6px 12px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid var(--outline);background:var(--surface2);color:var(--sub);cursor:pointer;user-select:none}
.chip.active{background:var(--accent);color:var(--accent-fg);border-color:transparent}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.card{background:var(--surface);border:1px solid var(--outline);border-radius:16px;padding:15px;display:flex;flex-direction:column;gap:8px;transition:.15s}
.card:hover{border-color:#38BDF866}
.card-top{display:flex;align-items:flex-start;justify-content:space-between;gap:8px}
.card-title{font-size:15.5px;font-weight:700;margin:0;word-break:keep-all}
.cat-pill{flex-shrink:0;font-size:11px;font-weight:700;padding:3px 9px;border-radius:999px;background:#183652;color:#BAE6FD;border:1px solid #38BDF844}
.meta{font-size:12px;color:var(--sub)}
.fork{font-size:12px;color:var(--accent);cursor:pointer}
.desc{font-size:13px;color:#CBD5E1;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;min-height:38px}
.badges{display:flex;flex-wrap:wrap;gap:5px;font-size:11.5px;color:var(--sub)}
.badge-warn{background:var(--warn-bg);color:var(--warn-fg);padding:2px 7px;border-radius:6px;font-weight:600}
.badge-tag{background:var(--surface2);padding:2px 7px;border-radius:6px}
.card-actions{display:flex;gap:6px;margin-top:auto;padding-top:6px}
.card-actions .btn{flex:1}
.empty{text-align:center;color:var(--sub);padding:48px 16px;background:var(--surface);border:1px solid var(--outline);border-radius:16px}
.modal-bg{position:fixed;inset:0;background:rgba(2,6,23,.78);display:none;align-items:center;justify-content:center;padding:16px;z-index:100}
.modal-bg.open{display:flex}
.modal{width:100%;max-width:760px;max-height:90vh;overflow:auto;background:var(--surface);border:1px solid var(--outline);border-radius:18px;padding:18px}
.modal-hdr{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px}
.modal-hdr h2{margin:0;font-size:18px}
pre.code{background:#090F1C;border:1px solid var(--outline);border-radius:12px;padding:12px;overflow:auto;max-height:340px;font-size:12px;line-height:1.45;color:#E2E8F0;margin:10px 0}
.comment{background:var(--surface2);border:1px solid var(--outline);border-radius:12px;padding:10px 12px;margin-top:8px}
.comment-meta{font-size:12px;color:var(--sub);margin-bottom:4px}
.toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);background:#0F172A;border:1px solid var(--accent);color:var(--text);padding:10px 18px;border-radius:999px;font-size:13px;display:none;z-index:200}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1><img class="logo" src="logo.svg" alt="A11yMCP">A11yMCP 루틴 스토어</h1>
    </div>
    <div class="hdr-links">
      <a class="btn primary sm" href="https://github.com/djjproject/a11ymcp/releases/latest" target="_blank" rel="noopener">최신 APK 다운로드</a>
      <a class="btn sm" href="https://github.com/djjproject/a11ymcp" target="_blank" rel="noopener">A11yMCP GitHub</a>
      <a class="btn sm" href="https://github.com/djjproject/a11ymcp-routines" target="_blank" rel="noopener">스토어 저장소</a>
    </div>
  </header>

  <section class="hero">
    <div>
      <div class="hero-kicker"><span class="dot"></span>Routine Store</div>
      <h2>안드로이드 자동화 루틴을<br>한 번의 탭으로 설치하세요</h2>
      <p id="subtitle">커뮤니티 자동화 루틴을 웹에서 둘러보고 A11yMCP 앱으로 바로 설치하세요.</p>
      <div class="hdr-links">
        <a class="btn primary" href="https://djjproject.github.io/a11ymcp/" target="_blank" rel="noopener">A11yMCP 웹 설치 마법사</a>
        <a class="btn" href="https://github.com/djjproject/a11ymcp/blob/master/docs/ROUTINES.md" target="_blank" rel="noopener">루틴 제작 가이드</a>
      </div>
    </div>
    <div class="hero-media">
      <img class="hero-img" src="hero_banner.jpg" alt="A11yMCP 온디바이스 안드로이드 MCP 서버 아키텍처">
      <span class="hero-badge"><span class="dot"></span>Routine Store</span>
    </div>
  </section>

  <div class="panel">
    <div class="search-row">
      <input id="search" type="search" placeholder="루틴 이름, 설명, 태그, 작성자 검색…">
    </div>
    <div id="chips" class="chips"></div>
  </div>

  <div id="grid" class="grid"></div>
</div>

<div id="modalBg" class="modal-bg" onclick="if(event.target===this)closeModal()">
  <div class="modal">
    <div class="modal-hdr">
      <h2 id="mTitle"></h2>
      <div style="display:flex;gap:6px">
        <button class="btn sm" id="mShareBtn">링크 복사</button>
        <button class="btn sm" onclick="closeModal()">✕</button>
      </div>
    </div>
    <div id="mMeta" class="meta"></div>
    <div id="mFork" class="fork" style="margin-top:4px;display:none"></div>
    <p id="mDesc" style="font-size:13.5px;color:#E2E8F0;margin:10px 0"></p>
    <div id="mTools" class="meta" style="margin-bottom:8px"></div>
    <div id="mWarn" style="margin-bottom:10px"></div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px">
      <button id="mOpenApp" class="btn primary sm">앱에서 설치</button>
      <button id="mCopyCode" class="btn sm">코드 복사</button>
      <a id="mGithubIssue" class="btn sm" href="#" target="_blank" rel="noopener">GitHub에서 별점·댓글 달기</a>
    </div>
    <pre id="mCode" class="code">불러오는 중…</pre>
    <h3 style="font-size:14px;margin:14px 0 6px">별점 및 댓글</h3>
    <div id="mComments" class="meta">불러오는 중…</div>
  </div>
</div>

<div id="needAppBg" class="modal-bg" onclick="if(event.target===this)closeNeedApp()">
  <div class="modal" style="max-width:420px;text-align:center">
    <h2 style="margin:0 0 8px;font-size:18px">A11yMCP 앱이 필요합니다</h2>
    <p id="needAppMsg" style="font-size:13.5px;color:#CBD5E1;margin:0 0 18px;line-height:1.6"></p>
    <div style="display:flex;flex-direction:column;gap:8px">
      <a class="btn primary" href="https://github.com/djjproject/a11ymcp" target="_blank" rel="noopener">A11yMCP GitHub로 이동</a>
      <a class="btn" href="https://github.com/djjproject/a11ymcp/releases/latest" target="_blank" rel="noopener">최신 APK 다운로드</a>
      <button class="btn" onclick="closeNeedApp()">닫기</button>
    </div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
const CATS = [
  ['all','전체'], ['general','기타'], ['finance','금융·결제'], ['shopping','쇼핑·혜택'],
  ['voucher','상품권·쿠폰'], ['utility','도구·유틸'], ['notification','알림·소통'],
  ['system','시스템·보안'], ['tutorial','예제·튜토리얼']
];
const CAT_MAP = Object.fromEntries(CATS);
let allItems = [];
let activeCat = 'all';
let currentCode = '';

function esc(s){return String(s||'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]))}
function toast(msg){const t=document.getElementById('toast');t.textContent=msg;t.style.display='block';clearTimeout(window._tt);window._tt=setTimeout(()=>t.style.display='none',2200)}
function normCat(c){return (c && c!=='none' && CAT_MAP[c]) ? c : 'general'}

function renderChips(){
  const wrap = document.getElementById('chips');
  wrap.innerHTML = CATS.map(([k,label])=>{
    const cnt = k==='all' ? allItems.length : allItems.filter(it=>normCat(it.category)===k).length;
    return `<button class="chip ${activeCat===k?'active':''}" onclick="setCat('${k}')">${esc(label)} (${cnt})</button>`;
  }).join('');
}
function setCat(k){activeCat=k;renderChips();renderGrid();}

function renderGrid(){
  const q = document.getElementById('search').value.trim().toLowerCase();
  const list = allItems.filter(it=>{
    if(activeCat!=='all' && normCat(it.category)!==activeCat) return false;
    if(!q) return true;
    const hay = [it.name,it.description,it.author,it.id,...(it.tags||[])].join(' ').toLowerCase();
    return hay.includes(q);
  });
  const g = document.getElementById('grid');
  if(!list.length){
    g.innerHTML = '<div class="empty" style="grid-column:1/-1">조건에 맞는 루틴이 없습니다.</div>';
    return;
  }
  g.innerHTML = list.map(it=>{
    const rating = it.rating_count>0 ? `★ ${Number(it.avg_rating).toFixed(1)} (${it.rating_count})` : '별점 없음';
    const badges = [];
    if(it.linked_task_count>0) badges.push(`<span class="badge-tag">⏰ ${it.linked_task_count}</span>`);
    if(it.linked_trigger_count>0) badges.push(`<span class="badge-tag">⚡ ${it.linked_trigger_count}</span>`);
    (it.risk_flags||[]).forEach(r=>badges.push(`<span class="badge-warn">⚠ ${esc(r)}</span>`));
    (it.tags||[]).forEach(t=>badges.push(`<span class="badge-tag">#${esc(t)}</span>`));
    const forkHtml = it.forked_from ? `<div class="fork" onclick="openDetail('${esc(it.forked_from)}')">🍴 @${esc(it.forked_from_author||it.forked_from)} 에서 포크됨</div>` : '';
    return `<div class="card">
      <div class="card-top">
        <h3 class="card-title">${esc(it.name)}</h3>
        <span class="cat-pill">${esc(CAT_MAP[normCat(it.category)])}</span>
      </div>
      <div class="meta">@${esc(it.author)} · v${it.store_version||1} · ${rating} · 💬 ${it.comment_count||0}</div>
      ${forkHtml}
      <div class="desc">${esc(it.description||'설명 없음')}</div>
      <div class="badges">${badges.join('')}</div>
      <div class="card-actions">
        <button class="btn primary sm" onclick="installInApp('${esc(it.id)}')">앱에서 설치</button>
        <button class="btn sm" onclick="openDetail('${esc(it.id)}')">상세 · 코드</button>
      </div>
    </div>`;
  }).join('');
}

async function openDetail(id){
  const it = allItems.find(x=>x.id===id);
  if(!it){toast('루틴을 찾을 수 없습니다.');return;}
  currentCode = '';
  document.getElementById('mTitle').textContent = it.name;
  const rating = it.rating_count>0 ? `★ ${Number(it.avg_rating).toFixed(1)} (${it.rating_count})` : '별점 없음';
  document.getElementById('mMeta').textContent = `@${it.author} · v${it.store_version||1} · ${CAT_MAP[normCat(it.category)]} · ${rating}`;
  const mFork = document.getElementById('mFork');
  if(it.forked_from){
    mFork.style.display='block';
    mFork.textContent = `🍴 @${it.forked_from_author||it.forked_from} 에서 포크됨 (원본 보기)`;
    mFork.onclick = ()=>openDetail(it.forked_from);
  } else { mFork.style.display='none'; }
  document.getElementById('mDesc').textContent = it.description||'';
  document.getElementById('mTools').textContent = (it.used_tools&&it.used_tools.length) ? ('사용 도구: '+it.used_tools.join(', ')) : '';
  document.getElementById('mWarn').innerHTML = (it.risk_flags&&it.risk_flags.length)
    ? `<span class="badge-warn">⚠ 민감 기능 포함 (${esc(it.risk_flags.join(', '))}). 설치 전 코드를 확인하세요.</span>` : '';
  document.getElementById('mOpenApp').onclick = ()=>installInApp(it.id);
  document.getElementById('mGithubIssue').href = it.issue_number>0
    ? `https://github.com/djjproject/a11ymcp-routines/issues/${it.issue_number}`
    : 'https://github.com/djjproject/a11ymcp-routines/issues';
  document.getElementById('mShareBtn').onclick = ()=>{
    const url = `https://djjproject.github.io/a11ymcp-routines/r/${it.id}/`;
    navigator.clipboard?.writeText(url);
    toast('공유 링크를 복사했습니다!');
  };
  document.getElementById('mCopyCode').onclick = ()=>{
    if(!currentCode) return;
    navigator.clipboard?.writeText(currentCode);
    toast('코드를 복사했습니다!');
  };
  document.getElementById('mCode').textContent = '불러오는 중…';
  document.getElementById('mComments').textContent = '불러오는 중…';
  document.getElementById('modalBg').classList.add('open');

  try{
    const rRes = await fetch((it.routine_path||`routines/${it.id}.json`)+`?t=${Date.now()}`);
    const rJson = await rRes.json();
    currentCode = rJson.code||'';
    document.getElementById('mCode').textContent = currentCode || '(코드 없음)';
  }catch(e){
    document.getElementById('mCode').textContent = '코드 로드 실패: '+e;
  }
  try{
    const cRes = await fetch((it.comments_path||`comments/${it.id}.json`)+`?t=${Date.now()}`);
    const cJson = await cRes.json();
    const list = cJson.comments||[];
    document.getElementById('mComments').innerHTML = list.length
      ? list.map(c=>`<div class="comment"><div class="comment-meta">@${esc(c.author)} ${c.rating>0?'· '+'★'.repeat(c.rating):''}</div><div>${esc(c.body||'')}</div></div>`).join('')
      : '아직 댓글이 없습니다.';
  }catch(e){
    document.getElementById('mComments').textContent = '아직 댓글이 없습니다.';
  }
}
function closeModal(){document.getElementById('modalBg').classList.remove('open');}
function closeNeedApp(){document.getElementById('needAppBg').classList.remove('open');}
function showNeedApp(name){
  document.getElementById('needAppMsg').textContent =
    `'${name||'이 루틴'}'을(를) 설치하려면 안드로이드 기기에 A11yMCP 앱이 설치되어 있어야 합니다.`;
  document.getElementById('needAppBg').classList.add('open');
}
function installInApp(id){
  const it = allItems.find(x=>x.id===id);
  const name = it ? it.name : id;
  const isAndroid = /Android/i.test(navigator.userAgent||'');
  if(!isAndroid){
    showNeedApp(name);
    return;
  }
  const deepLink = `a11ymcp://store/routine/${encodeURIComponent(id)}`;
  let hidden = false;
  const onVis = ()=>{ if(document.hidden) hidden = true; };
  document.addEventListener('visibilitychange', onVis, {once:true});
  window.location.href = deepLink;
  setTimeout(()=>{
    document.removeEventListener('visibilitychange', onVis);
    if(!hidden && !document.hidden){
      showNeedApp(name);
    }
  }, 1500);
}

document.getElementById('search').addEventListener('input', renderGrid);
(async()=>{
  try{
    const res = await fetch(`index.json?t=${Date.now()}`);
    const data = await res.json();
    allItems = data.routines||[];
    document.getElementById('subtitle').textContent = `총 ${allItems.length}개의 커뮤니티 루틴 · 웹에서 검색·코드 확인 후 A11yMCP 앱으로 바로 설치`;
    renderChips();
    renderGrid();
  }catch(e){
    document.getElementById('grid').innerHTML = `<div class="empty" style="grid-column:1/-1">스토어 로드 실패: ${esc(e)}</div>`;
  }
})();
</script>
</body>
</html>
"""


def process_all_pending_issues():
    if not TOKEN:
        return
    page = 1
    pending = []
    while True:
        batch = gh_api("GET", f"/repos/{REPO}/issues?state=open&per_page=100&page={page}")
        if not batch:
            break
        for it in batch:
            if it.get("pull_request"):
                continue
            title = (it.get("title") or "").strip()
            labels = {l.get("name", "") for l in (it.get("labels") or [])}
            num = it.get("number")
            if not num:
                continue
            if title.startswith("[Submit] ") or "approved" in labels:
                pending.append(("submit", num))
            elif title.startswith("[Delete] "):
                pending.append(("delete", num))
            elif title.startswith("[Category] "):
                pending.append(("category", num))
        if len(batch) < 100:
            break
        page += 1

    # Process oldest first so sequential updates/deletes apply in chronological order
    pending.sort(key=lambda x: x[1])
    for kind, num in pending:
        try:
            if kind == "submit":
                approve_submission_issue(num)
            elif kind == "delete":
                process_delete_issue(num)
            elif kind == "category":
                process_category_issue(num)
        except Exception as e:
            print(f"Warn: failed to process {kind} issue #{num}: {e}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--approve-issue", type=int, default=0)
    p.add_argument("--delete-issue", type=int, default=0)
    p.add_argument("--category-issue", type=int, default=0)
    p.add_argument("--process-pending", action="store_true")
    p.add_argument("--build-site", default="")
    args = p.parse_args()
    if args.process_pending:
        process_all_pending_issues()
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
