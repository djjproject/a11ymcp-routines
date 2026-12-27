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
ASSETS_DIR = "assets"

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
    prev_forked_from = ""
    prev_forked_from_author = ""
    if os.path.exists(out_path):
        try:
            with open(out_path, "r", encoding="utf-8") as f:
                prev_obj = json.load(f)
                prev_ver = int(prev_obj.get("store_version", 1))
                prev_author = (prev_obj.get("author") or "").strip()
                prev_forked_from = (prev_obj.get("forked_from") or "").strip()
                prev_forked_from_author = (prev_obj.get("forked_from_author") or "").strip()
        except Exception:
            prev_ver = 1

    # Protect existing routine from being overwritten by a different author if IDs collide
    repo_owner = REPO.split("/")[0].lower() if "/" in REPO else ""
    if prev_author and author.lower() != prev_author.lower() and author.lower() != repo_owner:
        rid = sanitize_id(f"{rid}_{issue_number}")
        out_path = os.path.join(ROUTINES_DIR, f"{rid}.json")
        prev_ver = 0
        prev_author = ""
        prev_forked_from = ""
        prev_forked_from_author = ""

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
    forked_from_val = sanitize_id(obj.get("forked_from")) if (obj.get("forked_from") or "").strip() else prev_forked_from
    forked_from_author_val = (obj.get("forked_from_author") or "").strip() or prev_forked_from_author
    if forked_from_val:
        normalized["forked_from"] = forked_from_val
    if forked_from_author_val:
        normalized["forked_from_author"] = forked_from_author_val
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
            os.path.join(ASSETS_DIR, "fonts", "NanumGothicBold.ttf" if bold else "NanumGothic.ttf"),
            os.path.expanduser("~/.local/share/fonts/NanumGothicBold.ttf" if bold else "~/.local/share/fonts/NanumGothic.ttf"),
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

    # Helper: pixel-width-aware line wrapping
    def wrap_lines(text, font, max_w, max_lines):
        lines = []
        cur = ""
        idx = 0
        n = len(text)
        while idx < n and len(lines) < max_lines:
            ch = text[idx]
            cand = cur + ch
            bb = draw.textbbox((0, 0), cand, font=font)
            if (bb[2] - bb[0]) <= max_w or not cur:
                cur = cand
                idx += 1
            else:
                lines.append(cur.rstrip())
                cur = ""
                while idx < n and text[idx] == " ":
                    idx += 1
        if cur and len(lines) < max_lines:
            lines.append(cur.rstrip())
        if idx < n and lines:
            last = lines[-1]
            while last and (draw.textbbox((0, 0), last + "…", font=font)[2] - draw.textbbox((0, 0), last + "…", font=font)[0]) > max_w:
                last = last[:-1]
            lines[-1] = last.rstrip() + "…"
        return lines

    # Title (up to 2 lines)
    title = clean_txt(item.get("name") or item.get("id"))
    title_lines = wrap_lines(title, f_title, W - 200, 2)
    if len(title_lines) >= 2:
        draw.text((100, 174), title_lines[0], fill=(248, 250, 252), font=f_title)
        draw.text((100, 238), title_lines[1], fill=(248, 250, 252), font=f_title)
        desc_y = 318
        max_desc_lines = 3
    else:
        draw.text((100, 186), title_lines[0] if title_lines else title, fill=(248, 250, 252), font=f_title)
        desc_y = 274
        max_desc_lines = 4

    # Description (up to 4 lines for 1-line title, 3 lines for 2-line title)
    desc = clean_txt((item.get("description") or "A11yMCP 자동화 루틴").replace("\n", " "))
    desc_lines = wrap_lines(desc, f_desc, W - 200, max_desc_lines)
    for li, line in enumerate(desc_lines):
        draw.text((100, desc_y + li * 44), line, fill=(148, 163, 184), font=f_desc)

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
        for p in (os.path.join(ASSETS_DIR, "fonts", "NanumGothicBold.ttf"),
                  os.path.expanduser("~/.local/share/fonts/NanumGothicBold.ttf"),
                  "/usr/share/fonts/truetype/nanum/NanumSquareB.ttf",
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

    # Compute fork children list & root ancestor lineage automatically from forked_from
    by_id = {it["id"]: it for it in items}
    children_map = {}
    for it in items:
        pf = it.get("forked_from") or ""
        if pf and pf in by_id and pf != it["id"]:
            children_map.setdefault(pf, []).append({
                "id": it["id"],
                "name": it["name"],
                "author": it["author"],
                "store_version": it["store_version"],
                "avg_rating": it["avg_rating"],
                "rating_count": it["rating_count"],
            })
    for pf, clist in children_map.items():
        clist.sort(key=lambda x: (-x["avg_rating"], -x["rating_count"], x["name"]))
    for it in items:
        child_forks = children_map.get(it["id"], [])
        it["fork_count"] = len(child_forks)
        it["forks"] = child_forks
        # Walk up fork chain to find root ancestor (depth >= 2)
        root_id = ""
        root_author = ""
        cur_id = it.get("forked_from") or ""
        seen = {it["id"]}
        depth = 0
        while cur_id and cur_id not in seen and depth < 12:
            seen.add(cur_id)
            depth += 1
            parent = by_id.get(cur_id)
            if not parent:
                break
            if depth >= 2:
                root_id = parent["id"]
                root_author = parent["author"]
            cur_id = parent.get("forked_from") or ""
        it["fork_root_id"] = root_id
        it["fork_root_author"] = root_author

    # Sort newest first (updated_at descending), then by rating and name
    items.sort(key=lambda x: (x.get("updated_at") or "", x.get("avg_rating") or 0.0, x.get("rating_count") or 0), reverse=True)
    for it in items:
        rid = it["id"]
        r_dir = os.path.join(site_dir, "r", rid)
        os.makedirs(r_dir, exist_ok=True)
        og_png_path = os.path.join(r_dir, "og.png")
        og_ok = render_og_card(og_png_path, it)
        og_hash = ""
        if og_ok and os.path.exists(og_png_path):
            with open(og_png_path, "rb") as ogf:
                og_hash = hashlib.sha256(ogf.read()).hexdigest()[:8]
        og_img_url = f"https://djjproject.github.io/a11ymcp-routines/r/{rid}/og.png" + (f"?h={og_hash}" if og_hash else "")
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
  var isEn = !((navigator.language||'').toLowerCase().startsWith('ko'));
  if(isEn){{
    document.getElementById('bOpen').textContent='Open in A11yMCP App';
    document.getElementById('bFallback').textContent='Tap here if app did not open (Android)';
    document.getElementById('bApk').textContent='Download Latest A11yMCP APK';
    document.getElementById('bWeb').textContent='View Code & Details in Web Store';
  }}
  var isAndroid=/Android/i.test(navigator.userAgent||'');
  if(isAndroid){{ window.location.href={json.dumps(deep_link)}; }}
}});
</script>
</head><body>
<div class="card">
  <h1>{esc_name}</h1>
  <div class="meta">@{esc_author} · v{it['store_version']} · A11yMCP Routine Store</div>
  <div class="desc">{esc_desc}</div>
  <a id="bOpen" class="btn primary" href="{deep_link}">A11yMCP 앱에서 열기</a>
  <a id="bFallback" class="btn secondary" href="{intent_link}">앱이 안 열리면 여기 클릭 (Android)</a>
  <a id="bApk" class="btn secondary" href="https://github.com/djjproject/a11ymcp/releases/latest">A11yMCP 최신 APK 다운로드</a>
  <a id="bWeb" class="btn secondary" href="../../?r={rid}">웹 루틴 스토어에서 상세 · 코드 보기</a>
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
    for fname in ("hero_banner.jpg", "logo.svg", "favicon.ico", "apple-touch-icon.png"):
        src = os.path.join(assets_dir, fname)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(site_dir, fname))
    flags_src = os.path.join(assets_dir, "flags")
    if os.path.isdir(flags_src):
        shutil.copytree(flags_src, os.path.join(site_dir, "flags"), dirs_exist_ok=True)
    render_store_hero_og(os.path.join(assets_dir, "hero_banner.jpg"), os.path.join(site_dir, "og-store.png"))
    with open(os.path.join(site_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(build_web_store_html())
    with open(os.path.join(site_dir, ".nojekyll"), "w", encoding="utf-8") as f:
        f.write("")
    print(f"Built Routine Store catalog with {len(items)} routine(s) in {site_dir}/")


def build_web_store_html():
    return """<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>A11yMCP Routine Store</title>
  <link rel="icon" href="favicon.ico" sizes="any" />
  <link rel="icon" type="image/svg+xml" href="logo.svg" />
  <link rel="apple-touch-icon" href="apple-touch-icon.png" />
  <meta property="og:title" content="A11yMCP Routine Store" />
  <meta property="og:description" content="A11yMCP 안드로이드 자동화 루틴 스토어 — 검색, 구문 강조 코드 뷰어, 별점·댓글, 원클릭 앱 설치" />
  <meta property="og:type" content="website" />
  <meta property="og:image" content="https://djjproject.github.io/a11ymcp-routines/og-store.png" />
  <meta property="og:image:width" content="1200" />
  <meta property="og:image:height" content="630" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:image" content="https://djjproject.github.io/a11ymcp-routines/og-store.png" />
  <link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin />
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css" />
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/styles/github-dark.min.css" />
  <script src="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/highlight.min.js"></script>
  <script src="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/languages/javascript.min.js"></script>
  <style>
    :root {
      --bg: #0d1117;
      --surface: #161b22;
      --surface-hover: #1c2128;
      --border: #30363d;
      --border-subtle: #21262d;
      --text: #e6edf3;
      --text-muted: #8b949e;
      --accent: #2f81f7;
      --accent-hover: #58a6ff;
      --warn-bg: rgba(187, 128, 9, 0.15);
      --warn-border: rgba(187, 128, 9, 0.4);
      --warn-text: #d29922;
      --code-bg: #0a0d12;
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: 'Pretendard Variable', 'Pretendard', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
      font-size: 14px;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    html.modal-open, body.modal-open {
      overflow: hidden;
      overscroll-behavior: none;
    }
    a { color: inherit; text-decoration: none; }
    button { font-family: inherit; cursor: pointer; }

    /* Top bar */
    .topbar {
      position: sticky; top: 0; z-index: 40;
      background: rgba(13, 17, 23, 0.92);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border-subtle);
    }
    .topbar-inner {
      max-width: 1120px; margin: 0 auto; padding: 12px 20px;
      display: flex; align-items: center; justify-content: space-between; gap: 16px;
    }
    .brand { display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 15px; white-space: nowrap; flex-shrink: 0; }
    .brand img { width: 26px; height: 26px; border-radius: 6px; flex-shrink: 0; }
    .brand .sep { color: var(--border); font-weight: 400; }
    .brand .sub { color: var(--text-muted); font-weight: 500; }
    .nav-actions { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }

    .btn {
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      height: 32px; padding: 0 12px; border-radius: 6px;
      font-size: 12.5px; font-weight: 600; white-space: nowrap; flex-shrink: 0;
      border: 1px solid var(--border); background: var(--surface); color: var(--text);
      transition: background .12s, border-color .12s;
    }
    .btn:hover { background: var(--surface-hover); border-color: #8b949e; }
    .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
    .btn-primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
    .btn-ghost { background: transparent; border-color: transparent; color: var(--text-muted); }
    .btn-ghost:hover { background: var(--surface); color: var(--text); border-color: var(--border-subtle); }
    .hide-mobile { display: inline-flex; }
    @media (max-width: 640px) {
      .topbar-inner { padding: 10px 14px; gap: 8px; }
      .brand .sep, .brand .sub, .hide-mobile { display: none; }
      .btn { height: 30px; padding: 0 10px; font-size: 12px; }
    }

    /* Main container */
    .container { max-width: 1120px; margin: 0 auto; padding: 20px 20px 72px; }

    /* Compact Banner */
    .banner {
      display: grid; grid-template-columns: 1fr 280px; gap: 20px; align-items: center;
      background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
      padding: 18px 20px; margin-bottom: 18px;
    }
    .banner h1 { margin: 0 0 6px; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }
    .banner p { margin: 0 0 12px; color: var(--text-muted); font-size: 13px; }
    .banner-links { display: flex; flex-wrap: wrap; gap: 8px; }
    .banner-thumb {
      width: 100%; border-radius: 8px; border: 1px solid var(--border);
      display: block; object-fit: cover;
    }
    @media (max-width: 720px) {
      .banner { grid-template-columns: 1fr; }
      .banner-thumb { max-height: 180px; }
    }

    /* Toolbar */
    .toolbar {
      display: flex; flex-direction: column; gap: 10px;
      margin-bottom: 16px;
    }
    .search-wrap { position: relative; }
    .search-wrap svg {
      position: absolute; left: 12px; top: 50%; transform: translateY(-50%);
      width: 15px; height: 15px; color: var(--text-muted); pointer-events: none;
    }
    .search-input {
      width: 100%; height: 38px; padding: 0 14px 0 36px;
      background: var(--bg); color: var(--text);
      border: 1px solid var(--border); border-radius: 6px; font-size: 13.5px; outline: none;
    }
    .search-input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(47, 129, 247, 0.2); }
    .tabs {
      display: flex; flex-wrap: wrap; gap: 6px;
      border-bottom: 1px solid var(--border-subtle); padding-bottom: 12px;
    }
    .tab {
      height: 28px; padding: 0 10px; border-radius: 6px;
      font-size: 12px; font-weight: 500;
      border: 1px solid transparent; background: transparent; color: var(--text-muted);
      transition: .12s;
    }
    .tab:hover { background: var(--surface); color: var(--text); }
    .tab.active {
      background: var(--surface); color: var(--text); font-weight: 600;
      border-color: var(--border);
    }
    .tab .cnt { color: var(--text-muted); margin-left: 4px; font-variant-numeric: tabular-nums; }

    /* Cards Grid */
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 12px; }
    .card {
      background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
      padding: 16px; display: flex; flex-direction: column; gap: 8px;
      transition: border-color .12s;
    }
    .card:hover { border-color: #6e7681; }
    .card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
    .card-title { margin: 0; font-size: 15px; font-weight: 600; color: var(--text); }
    .cat-tag {
      flex-shrink: 0; font-size: 11px; font-weight: 600;
      padding: 2px 8px; border-radius: 999px;
      background: var(--bg); border: 1px solid var(--border); color: var(--text-muted);
    }
    .meta { font-size: 12px; color: var(--text-muted); display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
    .star { color: #e3b341; }
    .fork-link { font-size: 12px; color: var(--accent-hover); background: none; border: none; padding: 0; text-align: left; }
    .fork-link:hover { text-decoration: underline; }
    .desc {
      margin: 0; font-size: 13px; color: #c9d1d9;
      display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
      min-height: 40px;
    }
    .badges { display: flex; flex-wrap: wrap; gap: 5px; }
    .pill {
      font-size: 11px; padding: 1px 7px; border-radius: 4px;
      background: var(--bg); border: 1px solid var(--border-subtle); color: var(--text-muted);
    }
    .pill-warn { background: var(--warn-bg); border-color: var(--warn-border); color: var(--warn-text); font-weight: 600; }
    .card-foot { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: auto; padding-top: 8px; }

    /* Modal */
    .modal-bg {
      position: fixed; inset: 0; z-index: 100;
      background: rgba(1, 4, 9, 0.78); backdrop-filter: blur(4px);
      display: none; align-items: center; justify-content: center; padding: 16px;
      overflow: hidden; overscroll-behavior: contain;
    }
    .modal-bg.open { display: flex; }
    .modal-bg.has-fullscreen { padding: 8px; }
    .modal {
      width: 100%; max-width: 880px;
      max-height: 92vh; max-height: 92dvh;
      overflow-y: auto; overscroll-behavior: contain; -webkit-overflow-scrolling: touch;
      background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
      padding: 20px; display: flex; flex-direction: column; gap: 14px;
    }
    .modal > * { flex-shrink: 0; }
    .modal.fullscreen {
      max-width: 98vw; height: 94vh; height: 94dvh; max-height: 94vh; max-height: 94dvh;
      overflow: hidden;
    }
    .modal.fullscreen > *:not(.modal-head):not(.code-viewer) { display: none !important; }
    .modal.fullscreen .code-viewer { flex: 1 1 auto; min-height: 0; }
    .modal-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
    .modal-head > div:first-child { min-width: 0; flex: 1; }
    .modal-head h2 { margin: 0; font-size: 18px; font-weight: 700; word-break: break-word; }

    /* Real IDE-style Code Viewer */
    .code-viewer {
      border: 1px solid var(--border); border-radius: 8px; overflow: hidden;
      background: var(--code-bg); display: flex; flex-direction: column;
      flex-shrink: 0;
    }
    .code-viewer-bar {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      flex-wrap: wrap; flex-shrink: 0;
      padding: 8px 12px; background: var(--surface); border-bottom: 1px solid var(--border);
      font-size: 12px; color: var(--text-muted);
    }
    .code-viewer-file { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text); font-weight: 600; word-break: break-all; }
    .code-viewer-tools { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
    .code-scroll {
      overflow: auto; max-height: 420px; -webkit-overflow-scrolling: touch;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12.5px; line-height: 1.55;
    }
    .modal.fullscreen .code-scroll { max-height: none; flex: 1 1 auto; min-height: 0; }
    @media (max-width: 640px) {
      .modal-bg { padding: 8px; }
      .modal-bg.has-fullscreen { padding: 0; }
      .modal { padding: 14px; gap: 12px; max-height: 94vh; max-height: 94dvh; }
      .modal.fullscreen {
        max-width: 100vw; height: 100vh; height: 100dvh; max-height: 100vh; max-height: 100dvh;
        border-radius: 0; border: none;
      }
      .modal-head h2 { font-size: 16px; }
      .code-scroll { max-height: 55vh; max-height: 55dvh; font-size: 12px; }
    }
    .code-table { width: 100%; border-collapse: collapse; table-layout: auto; }
    .code-table td { padding: 0; vertical-align: top; }
    .code-ln {
      user-select: none; text-align: right; color: #484f58;
      padding: 0 12px 0 10px !important; width: 1%; white-space: nowrap;
      border-right: 1px solid var(--border-subtle); background: #0d1117;
    }
    .code-line { padding: 0 14px !important; white-space: pre; }
    .code-scroll.wrap .code-line { white-space: pre-wrap; word-break: break-all; }
    .code-table tr:hover td { background: rgba(110, 118, 129, 0.08); }

    .comment {
      background: var(--bg); border: 1px solid var(--border-subtle);
      border-radius: 6px; padding: 10px 12px; margin-top: 8px;
    }
    .toast {
      position: fixed; bottom: 20px; right: 20px; z-index: 200;
      background: var(--surface); border: 1px solid var(--border); color: var(--text);
      padding: 9px 14px; border-radius: 6px; font-size: 13px; display: none;
      box-shadow: 0 8px 24px rgba(0,0,0,.45);
    }
    .empty {
      grid-column: 1 / -1; text-align: center; padding: 48px 16px;
      background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
      color: var(--text-muted);
    }
    footer {
      max-width: 1120px; margin: 0 auto; padding: 16px 20px 36px;
      border-top: 1px solid var(--border-subtle); color: var(--text-muted); font-size: 12px;
      display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px;
    }
  </style>
</head>
<body>

  <header class="topbar">
    <div class="topbar-inner">
      <a class="brand" href="./">
        <img src="logo.svg" alt="A11yMCP" />
        <span>A11yMCP</span>
        <span class="sep">/</span>
        <span class="sub">Routine Store</span>
      </a>
      <div class="nav-actions">
        <a id="navGuide" class="btn hide-mobile" href="https://djjproject.github.io/a11ymcp/" target="_blank" rel="noopener">설치 가이드</a>
        <a id="navApk" class="btn btn-primary" href="https://github.com/djjproject/a11ymcp/releases/latest" target="_blank" rel="noopener">APK 다운로드</a>
        <a class="btn" href="https://github.com/djjproject/a11ymcp-routines" target="_blank" rel="noopener"><svg width="15" height="15" fill="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path fill-rule="evenodd" clip-rule="evenodd" d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.53 1.032 1.53 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.118-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0112 6.844c.85.004 1.705.115 2.504.337 1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0022 12.017C22 6.484 17.522 2 12 2z"/></svg><span>GitHub</span></a>
        <button id="langToggle" type="button" class="btn" style="font-weight:600;min-width:64px" onclick="toggleLang()"><img src="flags/us.png" width="16" height="12" alt="EN" style="border-radius:2px" /><span>EN</span></button>
      </div>
    </div>
  </header>

  <main class="container">
    <section class="banner">
      <div>
        <h1>A11yMCP Routine Store</h1>
        <p id="subtitle">커뮤니티 자동화 루틴 카탈로그를 불러오는 중…</p>
        <div class="banner-links">
          <a id="linkProj" class="btn" href="https://github.com/djjproject/a11ymcp" target="_blank" rel="noopener">A11yMCP 프로젝트</a>
          <a id="linkDocs" class="btn" href="https://github.com/djjproject/a11ymcp/blob/master/docs/ROUTINES.md" target="_blank" rel="noopener">루틴 작성 문서</a>
        </div>
      </div>
      <img class="banner-thumb" src="og-store.png" alt="A11yMCP Routine Store" />
    </section>

    <div class="toolbar">
      <div class="search-wrap">
        <svg fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M21 21l-4.35-4.35m0 0A7.5 7.5 0 1010.5 18a7.5 7.5 0 006.15-3.35z"/></svg>
        <input id="search" class="search-input" type="search" placeholder="루틴 이름, 설명, 태그, 작성자 검색…" />
      </div>
      <div id="tabs" class="tabs"></div>
    </div>

    <div id="grid" class="grid"></div>
  </main>

  <footer>
    <span>A11yMCP Routine Store</span>
    <span>Powered by GitHub Pages · Issues · Actions</span>
  </footer>

  <!-- Routine Detail + Syntax-Highlighted Code Viewer Modal -->
  <div id="modalBg" class="modal-bg" onclick="if(event.target===this)closeModal()">
    <div id="modalBox" class="modal">
      <div class="modal-head">
        <div>
          <h2 id="mTitle"></h2>
          <div id="mMeta" class="meta" style="margin-top:4px"></div>
          <div id="mForkWrap" style="display:none;margin-top:4px;gap:8px;flex-wrap:wrap;align-items:center">
            <button id="mFork" type="button" class="fork-link"></button>
            <button id="mForkRoot" type="button" class="fork-link" style="display:none;color:var(--text-muted)"></button>
          </div>
        </div>
        <div style="display:flex;gap:6px;flex-shrink:0">
          <button id="mShareBtn" type="button" class="btn">링크 복사</button>
          <button type="button" class="btn" onclick="closeModal()">✕</button>
        </div>
      </div>

      <p id="mDesc" style="margin:0;color:#c9d1d9;font-size:13.5px"></p>
      <div id="mTools" class="meta" style="font-family:ui-monospace,monospace"></div>
      <div id="mWarn"></div>

      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button id="mOpenApp" type="button" class="btn btn-primary">앱에서 설치</button>
        <a id="mGithubIssue" class="btn" href="#" target="_blank" rel="noopener">GitHub에서 별점·댓글 달기</a>
      </div>

      <div id="mLinkedSection" style="display:none;border:1px solid var(--border);border-radius:8px;background:var(--bg);padding:12px">
        <div id="mLinkedTitle" style="font-weight:600;font-size:13px;margin-bottom:8px">연관 예약작업 · 트리거</div>
        <div id="mLinkedList" style="display:flex;flex-direction:column;gap:6px"></div>
        <div id="mLinkedNote" style="font-size:11.5px;color:var(--text-muted);margin-top:8px">※ 앱 설치 시 안전을 위해 꺼짐(OFF) 상태로 함께 추가됩니다.</div>
      </div>

      <div class="code-viewer">
        <div class="code-viewer-bar">
          <div>
            <span id="cvFile" class="code-viewer-file">routine.js</span>
            <span id="cvLines" style="margin-left:8px"></span>
          </div>
          <div class="code-viewer-tools">
            <button id="cvWrapBtn" type="button" class="btn btn-ghost" style="height:26px;padding:0 8px;font-size:11.5px">줄바꿈</button>
            <button id="cvFullBtn" type="button" class="btn btn-ghost" style="height:26px;padding:0 8px;font-size:11.5px">전체화면</button>
            <button id="mCopyCode" type="button" class="btn" style="height:26px;padding:0 10px;font-size:11.5px">복사</button>
          </div>
        </div>
        <div id="cvScroll" class="code-scroll">
          <div style="padding:16px;color:var(--text-muted)">불러오는 중…</div>
        </div>
      </div>

      <div id="mForksSection" style="display:none;border-top:1px solid var(--border-subtle);padding-top:12px">
        <div id="mForksTitle" style="font-weight:600;font-size:13.5px;margin-bottom:8px">이 루틴에서 포크된 버전</div>
        <div id="mForksList" style="display:flex;flex-direction:column;gap:6px"></div>
      </div>

      <div style="border-top:1px solid var(--border-subtle);padding-top:12px">
        <div id="mCommentsTitle" style="font-weight:600;font-size:13.5px;margin-bottom:4px">별점 및 댓글</div>
        <div id="mComments" class="meta">불러오는 중…</div>
      </div>
    </div>
  </div>

  <!-- Need App Modal -->
  <div id="needAppBg" class="modal-bg" onclick="if(event.target===this)closeNeedApp()">
    <div class="modal" style="max-width:420px;text-align:center">
      <div style="display:flex;justify-content:center">
        <img src="logo.svg" alt="A11yMCP" style="width:40px;height:40px;border-radius:10px" />
      </div>
      <h2 id="needAppTitle" style="margin:0;font-size:17px">A11yMCP 앱이 필요합니다</h2>
      <p id="needAppMsg" style="margin:0;color:var(--text-muted);font-size:13.5px"></p>
      <div style="display:flex;flex-direction:column;gap:8px;margin-top:4px">
        <a id="needAppGh" class="btn btn-primary" style="height:38px" href="https://github.com/djjproject/a11ymcp" target="_blank" rel="noopener">A11yMCP GitHub로 이동</a>
        <a id="needAppApk" class="btn" style="height:38px" href="https://github.com/djjproject/a11ymcp/releases/latest" target="_blank" rel="noopener">최신 APK 다운로드</a>
        <button id="needAppClose" type="button" class="btn btn-ghost" onclick="closeNeedApp()">닫기</button>
      </div>
    </div>
  </div>

  <div id="toast" class="toast"></div>

<script>
const I18N = {
  ko: {
    cats: {
      all:'전체', general:'기타', finance:'금융·결제', shopping:'쇼핑·혜택',
      voucher:'상품권·쿠폰', utility:'도구·유틸', notification:'알림·소통',
      system:'시스템·보안', tutorial:'예제·튜토리얼'
    },
    navGuide:'설치 가이드', navGuideUrl:'https://djjproject.github.io/a11ymcp/',
    navApk:'APK 다운로드', linkProj:'A11yMCP 프로젝트', linkDocs:'루틴 작성 문서',
    searchPh:'루틴 이름, 설명, 태그, 작성자 검색…',
    subtitle:(n)=>`등록된 커뮤니티 루틴 ${n}개 · 구문 강조 코드 뷰어 확인 후 앱으로 바로 설치`,
    loadingCatalog:'커뮤니티 자동화 루틴 카탈로그를 불러오는 중…',
    empty:'조건에 맞는 루틴이 없습니다.',
    noRating:'별점 없음', noDesc:'설명 없음',
    schedBadge:(n)=>`⏰ 예약 ${n}`, trigBadge:(n)=>`⚡ 트리거 ${n}`,
    forkedFrom:(a)=>`🍴 @${a} 에서 포크됨`,
    forkedFromDetail:(a)=>`🍴 @${a} 에서 포크됨 (보기)`,
    forkRootSuffix:(a)=>` (원본 @${a})`,
    forkRootBtn:(a)=>`← 원본 @${a} 보기`,
    forksTitle:(n)=>`🍴 이 루틴에서 포크된 버전 (${n})`,
    btnInstall:'앱에서 설치', btnDetail:'코드 · 상세',
    btnShare:'링크 복사', btnGithubIssue:'GitHub에서 별점·댓글 달기',
    btnWrap:'줄바꿈', btnFull:'전체화면', btnCollapse:'축소', btnCopy:'복사',
    usedTools:'사용 도구: ',
    riskWarn:(r)=>`⚠ 민감 기능 포함 (${r}). 설치 전 코드를 확인하세요.`,
    linkedTitle:(t,tr)=>`연관 예약작업(${t}) · 트리거(${tr})`,
    linkedNote:'※ 앱 설치 시 안전을 위해 꺼짐(OFF) 상태로 함께 추가됩니다.',
    schedDefault:'예약작업', trigDefault:'트리거',
    days:['','일','월','화','수','목','금','토'],
    schedDaily:(hm)=>`매일 ${hm}`, schedWeekly:(ds,hm)=>`매주(${ds}) ${hm}`,
    schedInterval:(m)=>`${m}분마다`, schedOnce:'1회 예약',
    titleLbl:'제목:', textLbl:'내용:',
    commentsTitle:'별점 및 댓글', loading:'불러오는 중…', noComments:'아직 댓글이 없습니다.',
    noCode:'// (코드 없음)', codeErr:(e)=>`코드 로드 실패: ${e}`,
    notFound:'루틴을 찾을 수 없습니다.',
    copiedLink:'공유 링크를 복사했습니다.', copiedCode:'코드를 복사했습니다.',
    needAppTitle:'A11yMCP 앱이 필요합니다',
    needAppMsg:(name)=>`'${name||'이 루틴'}'을(를) 설치하려면 안드로이드 기기에 A11yMCP 앱이 설치되어 있어야 합니다.`,
    needAppGh:'A11yMCP GitHub로 이동', needAppApk:'최신 APK 다운로드', btnClose:'닫기',
    loadFail:(e)=>`스토어 로드 실패: ${e}`,
    toggleHtml:'<img src="flags/us.png" width="16" height="12" alt="EN" style="border-radius:2px" /><span>EN</span>'
  },
  en: {
    cats: {
      all:'All', general:'Other', finance:'Finance & Pay', shopping:'Shopping & Perks',
      voucher:'Vouchers & Coupons', utility:'Tools & Utility', notification:'Notify & Social',
      system:'System & Security', tutorial:'Examples & Tutorials'
    },
    navGuide:'Setup Guide', navGuideUrl:'https://djjproject.github.io/a11ymcp/en/',
    navApk:'Download APK', linkProj:'A11yMCP Project', linkDocs:'Routine Guide',
    searchPh:'Search routines by name, description, tag, or author…',
    subtitle:(n)=>`${n} community routines · Inspect syntax-highlighted code and install directly into A11yMCP`,
    loadingCatalog:'Loading community routine catalog…',
    empty:'No routines match your search.',
    noRating:'No ratings', noDesc:'No description',
    schedBadge:(n)=>`⏰ Schedule ${n}`, trigBadge:(n)=>`⚡ Trigger ${n}`,
    forkedFrom:(a)=>`🍴 Forked from @${a}`,
    forkedFromDetail:(a)=>`🍴 Forked from @${a} (View)`,
    forkRootSuffix:(a)=>` (original @${a})`,
    forkRootBtn:(a)=>`← View original @${a}`,
    forksTitle:(n)=>`🍴 Forked versions (${n})`,
    btnInstall:'Install in App', btnDetail:'Code · Details',
    btnShare:'Copy Link', btnGithubIssue:'Rate & Comment on GitHub',
    btnWrap:'Wrap', btnFull:'Fullscreen', btnCollapse:'Exit', btnCopy:'Copy',
    usedTools:'Tools used: ',
    riskWarn:(r)=>`⚠ Sensitive capabilities (${r}). Review code before installing.`,
    linkedTitle:(t,tr)=>`Linked Schedules (${t}) · Triggers (${tr})`,
    linkedNote:'* Installed OFF by default for safety.',
    schedDefault:'Scheduled Task', trigDefault:'Trigger',
    days:['','Sun','Mon','Tue','Wed','Thu','Fri','Sat'],
    schedDaily:(hm)=>`Daily ${hm}`, schedWeekly:(ds,hm)=>`Weekly (${ds}) ${hm}`,
    schedInterval:(m)=>`Every ${m} min`, schedOnce:'One-time',
    titleLbl:'Title:', textLbl:'Text:',
    commentsTitle:'Ratings & Comments', loading:'Loading…', noComments:'No comments yet.',
    noCode:'// (no code)', codeErr:(e)=>`Failed to load code: ${e}`,
    notFound:'Routine not found.',
    copiedLink:'Share link copied.', copiedCode:'Code copied.',
    needAppTitle:'A11yMCP App Required',
    needAppMsg:(name)=>`To install '${name||'this routine'}', please install the A11yMCP app on your Android device.`,
    needAppGh:'Open A11yMCP on GitHub', needAppApk:'Download Latest APK', btnClose:'Close',
    loadFail:(e)=>`Failed to load store: ${e}`,
    toggleHtml:'<img src="flags/kr.png" width="16" height="12" alt="KO" style="border-radius:2px" /><span>한국어</span>'
  }
};
const CAT_KEYS = ['all','general','finance','shopping','voucher','utility','notification','system','tutorial'];
function detectInitialLang(){
  const qp = new URLSearchParams(location.search).get('lang');
  if(qp==='en' || qp==='ko') return qp;
  const saved = localStorage.getItem('a11y_store_lang');
  if(saved==='en' || saved==='ko') return saved;
  return (navigator.language||'').toLowerCase().startsWith('ko') ? 'ko' : 'en';
}
let lang = detectInitialLang();
const T = ()=>I18N[lang];
let allItems = [];
let activeCat = 'all';
let currentCode = '';
let currentOpenId = '';

function esc(s){return String(s||'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]))}
function toast(msg){
  const t=document.getElementById('toast');
  t.textContent=msg; t.style.display='block';
  clearTimeout(window._tt);
  window._tt=setTimeout(()=>t.style.display='none',2200);
}
function normCat(c){return (c && c!=='none' && I18N.ko.cats[c]) ? c : 'general'}
function catLabel(c){return T().cats[normCat(c)] || T().cats.general}

function applyStaticI18n(){
  const t = T();
  document.documentElement.lang = lang;
  const g = document.getElementById('navGuide');
  if(g){ g.textContent = t.navGuide; g.href = t.navGuideUrl; }
  document.getElementById('navApk').textContent = t.navApk;
  document.getElementById('langToggle').innerHTML = t.toggleHtml;
  document.getElementById('linkProj').textContent = t.linkProj;
  document.getElementById('linkDocs').textContent = t.linkDocs;
  document.getElementById('search').placeholder = t.searchPh;
  if(allItems.length) document.getElementById('subtitle').textContent = t.subtitle(allItems.length);
  document.getElementById('mShareBtn').textContent = t.btnShare;
  document.getElementById('mOpenApp').textContent = t.btnInstall;
  document.getElementById('mGithubIssue').textContent = t.btnGithubIssue;
  document.getElementById('mLinkedNote').textContent = t.linkedNote;
  document.getElementById('cvWrapBtn').textContent = t.btnWrap;
  const isFs = document.getElementById('modalBox').classList.contains('fullscreen');
  document.getElementById('cvFullBtn').textContent = isFs ? t.btnCollapse : t.btnFull;
  document.getElementById('mCopyCode').textContent = t.btnCopy;
  document.getElementById('mCommentsTitle').textContent = t.commentsTitle;
  document.getElementById('needAppTitle').textContent = t.needAppTitle;
  document.getElementById('needAppGh').textContent = t.needAppGh;
  document.getElementById('needAppApk').textContent = t.needAppApk;
  document.getElementById('needAppClose').textContent = t.btnClose;
}
function toggleLang(){
  lang = (lang === 'ko') ? 'en' : 'ko';
  localStorage.setItem('a11y_store_lang', lang);
  applyStaticI18n();
  renderTabs();
  renderGrid();
  if(document.getElementById('modalBg').classList.contains('open') && currentOpenId){
    openDetail(currentOpenId);
  }
}

function renderTabs(){
  const t = T();
  document.getElementById('tabs').innerHTML = CAT_KEYS.map(k=>{
    const cnt = k==='all' ? allItems.length : allItems.filter(it=>normCat(it.category)===k).length;
    return `<button type="button" class="tab ${activeCat===k?'active':''}" onclick="setCat('${k}')">${esc(t.cats[k])}<span class="cnt">${cnt}</span></button>`;
  }).join('');
}
function setCat(k){activeCat=k;renderTabs();renderGrid();}

function renderCodeViewer(code, fileName){
  document.getElementById('cvFile').textContent = fileName;
  const lines = (code || '').split('\\n');
  document.getElementById('cvLines').textContent = `${lines.length} lines`;
  let highlightedHtml = '';
  try {
    if (window.hljs) {
      highlightedHtml = window.hljs.highlight(code || '', { language: 'javascript' }).value;
    } else {
      highlightedHtml = esc(code || '');
    }
  } catch (e) {
    highlightedHtml = esc(code || '');
  }
  const hLines = highlightedHtml.split('\\n');
  const rows = hLines.map((ln, idx) =>
    `<tr><td class="code-ln">${idx + 1}</td><td class="code-line hljs">${ln || ' '}</td></tr>`
  ).join('');
  document.getElementById('cvScroll').innerHTML = `<table class="code-table"><tbody>${rows}</tbody></table>`;
}

function renderGrid(){
  const t = T();
  const q = document.getElementById('search').value.trim().toLowerCase();
  const list = allItems.filter(it=>{
    if(activeCat!=='all' && normCat(it.category)!==activeCat) return false;
    if(!q) return true;
    const hay = [it.name,it.description,it.author,it.id,...(it.tags||[])].join(' ').toLowerCase();
    return hay.includes(q);
  });
  const g = document.getElementById('grid');
  if(!list.length){
    g.innerHTML = `<div class="empty">${esc(t.empty)}</div>`;
    return;
  }
  g.innerHTML = list.map(it=>{
    const rating = it.rating_count>0 ? `<span class="star">★ ${Number(it.avg_rating).toFixed(1)}</span> (${it.rating_count})` : esc(t.noRating);
    const badges = [];
    if(it.linked_task_count>0) badges.push(`<span class="pill">${esc(t.schedBadge(it.linked_task_count))}</span>`);
    if(it.linked_trigger_count>0) badges.push(`<span class="pill">${esc(t.trigBadge(it.linked_trigger_count))}</span>`);
    (it.risk_flags||[]).forEach(r=>badges.push(`<span class="pill pill-warn">⚠ ${esc(r)}</span>`));
    (it.tags||[]).slice(0,5).forEach(tg=>badges.push(`<span class="pill">#${esc(tg)}</span>`));
    const forkParentLabel = it.forked_from_author||it.forked_from;
    const forkRootSuffix = (it.fork_root_id && it.fork_root_id !== it.forked_from)
      ? t.forkRootSuffix(it.fork_root_author||it.fork_root_id) : '';
    const forkHtml = it.forked_from
      ? `<button type="button" class="fork-link" onclick="openDetail('${esc(it.forked_from)}')">${esc(t.forkedFrom(forkParentLabel) + forkRootSuffix)}</button>` : '';
    const forkMeta = (it.fork_count > 0) ? `<span>·</span><span>🍴 ${it.fork_count}</span>` : '';
    return `<article class="card">
      <div class="card-head">
        <h3 class="card-title">${esc(it.name)}</h3>
        <span class="cat-tag">${esc(catLabel(it.category))}</span>
      </div>
      <div class="meta"><span>@${esc(it.author)}</span><span>·</span><span>v${it.store_version||1}</span><span>·</span><span>${rating}</span><span>·</span><span>💬 ${it.comment_count||0}</span>${forkMeta}</div>
      ${forkHtml}
      <p class="desc">${esc(it.description||t.noDesc)}</p>
      <div class="badges">${badges.join('')}</div>
      <div class="card-foot">
        <button type="button" class="btn btn-primary" onclick="installInApp('${esc(it.id)}')">${esc(t.btnInstall)}</button>
        <button type="button" class="btn" onclick="openDetail('${esc(it.id)}')">${esc(t.btnDetail)}</button>
      </div>
    </article>`;
  }).join('');
}

async function openDetail(id){
  const t = T();
  const it = allItems.find(x=>x.id===id);
  if(!it){toast(t.notFound);return;}
  currentOpenId = id;
  currentCode = '';
  const modalBox = document.getElementById('modalBox');
  modalBox.classList.remove('fullscreen');
  document.getElementById('modalBg').classList.remove('has-fullscreen');
  document.getElementById('cvFullBtn').textContent = t.btnFull;
  modalBox.scrollTop = 0;
  document.getElementById('mTitle').textContent = it.name;
  const rating = it.rating_count>0 ? `★ ${Number(it.avg_rating).toFixed(1)} (${it.rating_count})` : t.noRating;
  document.getElementById('mMeta').textContent = `@${it.author} · v${it.store_version||1} · ${catLabel(it.category)} · ${rating}`;
  const mForkWrap = document.getElementById('mForkWrap');
  const mFork = document.getElementById('mFork');
  const mForkRoot = document.getElementById('mForkRoot');
  if(it.forked_from){
    mForkWrap.style.display='flex';
    mFork.textContent = t.forkedFromDetail(it.forked_from_author||it.forked_from);
    mFork.onclick = ()=>openDetail(it.forked_from);
    if(it.fork_root_id && it.fork_root_id !== it.forked_from){
      mForkRoot.style.display='inline-block';
      mForkRoot.textContent = t.forkRootBtn(it.fork_root_author||it.fork_root_id);
      mForkRoot.onclick = ()=>openDetail(it.fork_root_id);
    } else {
      mForkRoot.style.display='none';
    }
  } else { mForkWrap.style.display='none'; }

  const mForksSection = document.getElementById('mForksSection');
  const mForksList = document.getElementById('mForksList');
  if(it.forks && it.forks.length > 0){
    mForksSection.style.display='block';
    document.getElementById('mForksTitle').textContent = t.forksTitle(it.forks.length);
    mForksList.innerHTML = it.forks.map(fk=>{
      const fr = fk.rating_count>0 ? `★ ${Number(fk.avg_rating).toFixed(1)} (${fk.rating_count})` : t.noRating;
      return `<button type="button" class="btn" style="justify-content:space-between;width:100%;height:auto;padding:8px 12px;text-align:left" onclick="openDetail('${esc(fk.id)}')">
        <span style="font-weight:600;color:var(--text)">${esc(fk.name)}</span>
        <span style="font-size:12px;color:var(--text-muted)">@${esc(fk.author)} · v${fk.store_version||1} · ${fr}</span>
      </button>`;
    }).join('');
  } else {
    mForksSection.style.display='none';
    mForksList.innerHTML = '';
  }
  document.getElementById('mDesc').textContent = it.description||'';
  document.getElementById('mTools').textContent = (it.used_tools&&it.used_tools.length) ? (t.usedTools+it.used_tools.join(', ')) : '';
  document.getElementById('mWarn').innerHTML = (it.risk_flags&&it.risk_flags.length)
    ? `<div class="pill pill-warn" style="padding:6px 10px;display:inline-block">${esc(t.riskWarn(it.risk_flags.join(', ')))}</div>` : '';
  document.getElementById('mOpenApp').onclick = ()=>installInApp(it.id);
  document.getElementById('mGithubIssue').href = it.issue_number>0
    ? `https://github.com/djjproject/a11ymcp-routines/issues/${it.issue_number}`
    : 'https://github.com/djjproject/a11ymcp-routines/issues';
  document.getElementById('mShareBtn').onclick = ()=>{
    const url = `https://djjproject.github.io/a11ymcp-routines/r/${it.id}/`;
    navigator.clipboard?.writeText(url);
    toast(T().copiedLink);
  };
  document.getElementById('mCopyCode').onclick = ()=>{
    if(!currentCode) return;
    navigator.clipboard?.writeText(currentCode);
    toast(T().copiedCode);
  };
  document.getElementById('cvFile').textContent = `${it.id}.js`;
  document.getElementById('cvLines').textContent = '';
  document.getElementById('cvScroll').innerHTML = `<div style="padding:16px;color:var(--text-muted)">${esc(t.loading)}</div>`;
  document.getElementById('mComments').textContent = t.loading;
  const mLinkedSection = document.getElementById('mLinkedSection');
  const mLinkedList = document.getElementById('mLinkedList');
  mLinkedSection.style.display = 'none';
  mLinkedList.innerHTML = '';
  document.getElementById('modalBg').classList.add('open');
  syncBodyScrollLock();

  try{
    const rRes = await fetch((it.routine_path||`routines/${it.id}.json`)+`?t=${Date.now()}`);
    const rJson = await rRes.json();
    currentCode = rJson.code||'';
    renderCodeViewer(currentCode || t.noCode, `${it.id}.js`);
    const tasks = Array.isArray(rJson.scheduled_tasks) ? rJson.scheduled_tasks : [];
    const trigs = Array.isArray(rJson.notification_triggers) ? rJson.notification_triggers : [];
    if(tasks.length || trigs.length){
      const rows = [];
      const dayNames = t.days;
      tasks.forEach(tk=>{
        const hh = String(tk.hour??0).padStart(2,'0'), mm = String(tk.minute??0).padStart(2,'0');
        let sched = tk.schedule_type||'daily';
        if(sched==='daily') sched = t.schedDaily(`${hh}:${mm}`);
        else if(sched==='weekly'){
          const ds = (tk.days_of_week||[]).map(d=>dayNames[d]||d).join(',');
          sched = t.schedWeekly(ds, `${hh}:${mm}`);
        } else if(sched==='interval') sched = t.schedInterval(tk.interval_minutes||60);
        else if(sched==='once') sched = t.schedOnce;
        rows.push(`<div style="padding:8px 10px;border:1px solid var(--border-subtle);border-radius:6px;background:var(--surface)"><div style="font-size:13px;font-weight:600;color:var(--text)">⏰ ${esc(tk.name||t.schedDefault)}</div><div style="font-size:12px;color:var(--text-muted);margin-top:2px">${esc(sched)}</div></div>`);
      });
      trigs.forEach(tr=>{
        const parts = [];
        if(tr.trigger_type) parts.push(tr.trigger_type);
        if(tr.package_name) parts.push(tr.package_name);
        if(tr.config && tr.config.event) parts.push(tr.config.event);
        if(tr.title) parts.push(t.titleLbl+tr.title);
        if(tr.text) parts.push(t.textLbl+tr.text);
        const sub = tr.description || parts.join(' · ') || t.trigDefault;
        rows.push(`<div style="padding:8px 10px;border:1px solid var(--border-subtle);border-radius:6px;background:var(--surface)"><div style="font-size:13px;font-weight:600;color:var(--text)">⚡ ${esc(tr.name||t.trigDefault)}</div><div style="font-size:12px;color:var(--text-muted);margin-top:2px">${esc(sub)}</div></div>`);
      });
      document.getElementById('mLinkedTitle').textContent = t.linkedTitle(tasks.length, trigs.length);
      mLinkedList.innerHTML = rows.join('');
      mLinkedSection.style.display = 'block';
    }
  }catch(e){
    document.getElementById('cvScroll').innerHTML = `<div style="padding:16px;color:#f85149">${esc(t.codeErr(e))}</div>`;
  }
  try{
    const cRes = await fetch((it.comments_path||`comments/${it.id}.json`)+`?t=${Date.now()}`);
    const cJson = await cRes.json();
    const list = cJson.comments||[];
    document.getElementById('mComments').innerHTML = list.length
      ? list.map(c=>`<div class="comment"><div class="meta" style="margin-bottom:4px"><span>@${esc(c.author)}</span>${c.rating>0?`<span>·</span><span class="star">${'★'.repeat(c.rating)}</span>`:''}</div><div style="color:var(--text);font-size:13px">${esc(c.body||'')}</div></div>`).join('')
      : t.noComments;
  }catch(e){
    document.getElementById('mComments').textContent = t.noComments;
  }
}

function syncBodyScrollLock(){
  const anyOpen = document.getElementById('modalBg').classList.contains('open')
    || document.getElementById('needAppBg').classList.contains('open');
  document.documentElement.classList.toggle('modal-open', anyOpen);
  document.body.classList.toggle('modal-open', anyOpen);
}
['modalBg','needAppBg'].forEach(id=>{
  const el = document.getElementById(id);
  el.addEventListener('touchmove', e=>{ if(e.target===el) e.preventDefault(); }, {passive:false});
});
document.getElementById('cvWrapBtn').onclick = ()=>{
  document.getElementById('cvScroll').classList.toggle('wrap');
};
document.getElementById('cvFullBtn').onclick = ()=>{
  const box = document.getElementById('modalBox');
  const isFs = box.classList.toggle('fullscreen');
  document.getElementById('modalBg').classList.toggle('has-fullscreen', isFs);
  document.getElementById('cvFullBtn').textContent = isFs ? T().btnCollapse : T().btnFull;
};
function closeModal(){
  currentOpenId = '';
  document.getElementById('modalBg').classList.remove('open','has-fullscreen');
  document.getElementById('modalBox').classList.remove('fullscreen');
  document.getElementById('cvFullBtn').textContent = T().btnFull;
  syncBodyScrollLock();
}
function closeNeedApp(){
  document.getElementById('needAppBg').classList.remove('open');
  syncBodyScrollLock();
}
function showNeedApp(name){
  document.getElementById('needAppMsg').textContent = T().needAppMsg(name);
  document.getElementById('needAppBg').classList.add('open');
  syncBodyScrollLock();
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
document.addEventListener('keydown', e=>{ if(e.key==='Escape'){ closeModal(); closeNeedApp(); } });
(async()=>{
  applyStaticI18n();
  try{
    const res = await fetch(`index.json?t=${Date.now()}`);
    const data = await res.json();
    allItems = data.routines||[];
    document.getElementById('subtitle').textContent = T().subtitle(allItems.length);
    renderTabs();
    renderGrid();
    const targetRid = new URLSearchParams(location.search).get('r')
      || (location.hash.startsWith('#r=') ? decodeURIComponent(location.hash.slice(3)) : '');
    if(targetRid && allItems.some(x=>x.id===targetRid)){
      openDetail(targetRid);
    }
  }catch(e){
    document.getElementById('grid').innerHTML = `<div class="empty">${esc(T().loadFail(e))}</div>`;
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
