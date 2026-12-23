#!/usr/bin/env python3
"""Push a daily GitHub progress digest to Feishu as an interactive card.

Reuses ``update_activity.search_issues`` so the digest sees exactly the same
items as the profile README, then adds what changed since the last run:
new replies, reviews, merges/closures, and mechanical PR health.

Requires only the standard library, GITHUB_TOKEN (Actions' own token, so only
public repositories are visible) and the Feishu app credentials when --send.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from update_activity import USERNAME, search_issues  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
API_ROOT = "https://api.github.com"
FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages"
# 人机互助协会（群聊）；ou_ 前缀则按私聊投递
DEFAULT_TARGET = "oc_c8b8477ec53b25c5326396f00e61e779"

SNIPPET_LEN = 80         # 评论摘录长度
TITLE_LEN = 70           # 标题超过就截断，保持卡片整洁
MAX_PR_HEALTH = 25       # 最多给多少个开放 PR 查 CI / 冲突


class DigestError(RuntimeError):
    pass


# ---------------------------------------------------------------- GitHub REST

def api_get(path: str, **params) -> Any:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        raise DigestError("GITHUB_TOKEN is required for GitHub API requests")
    url = f"{API_ROOT}/{path.lstrip('/')}"
    if params:
        url += "?" + urlencode(params)
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "BorisZhangYYY-feishu-digest",
    })
    try:
        with urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raise DigestError(f"GitHub API HTTP {exc.code} on {path}") from exc
    except URLError as exc:
        raise DigestError(f"GitHub API request failed on {path}: {exc.reason}") from exc
    return json.loads(body) if body.strip() else None


# ---------------------------------------------------------------- 小工具

def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TZ)
    except ValueError:
        return None


def utc_param(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt(moment: datetime | None) -> str:
    return moment.astimezone(TZ).strftime("%m-%d %H:%M") if moment else "?"


def md_escape(raw: str) -> str:
    """Keep arbitrary issue text from breaking the card's lark_md."""
    return re.sub(r"([\\\[\]*_`<>])", r"\\\1", raw)


def snippet(body: str | None) -> str:
    text = re.sub(r"<!--.*?-->", " ", body or "", flags=re.S)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    return md_escape(text[:SNIPPET_LEN] + ("…" if len(text) > SNIPPET_LEN else ""))


def grey(text: str) -> str:
    return f"<font color='grey'>{text}</font>"


# ---------------------------------------------------------------- 数据

def normalize(item: dict, scope: str) -> dict:
    pr = item.get("pull_request") or {}
    return {
        "repo": item["repository_url"].split("/repos/", 1)[1],
        "number": int(item["number"]),
        "kind": "pr" if pr else "issue",
        "state": item.get("state"),
        "state_reason": item.get("state_reason"),
        "merged_at": parse_ts(pr.get("merged_at")),
        "closed_at": parse_ts(item.get("closed_at")),
        "title": re.sub(r"\s+", " ", item.get("title") or "").strip(),
        "url": item["html_url"],
        "created_at": parse_ts(item.get("created_at")),
        "updated_at": parse_ts(item.get("updated_at")),
        "scope": scope,
    }


def link(entry: dict) -> str:
    title = entry["title"]
    if len(title) > TITLE_LEN:
        title = title[:TITLE_LEN] + "…"
    return f"**[{md_escape(entry['repo'])} #{entry['number']}]({entry['url']})** {md_escape(title)}"


def collect(since: datetime) -> dict[str, dict]:
    since_date = since.date().isoformat()
    queries = [
        (f"author:{USERNAME} is:open archived:false", "authored"),
        (f"involves:{USERNAME} is:open -author:{USERNAME} archived:false", "involved"),
        (f"review-requested:{USERNAME} is:pr is:open archived:false", "review_requested"),
        (f"author:{USERNAME} updated:>={since_date} archived:false", "authored"),
        (f"involves:{USERNAME} updated:>={since_date} -author:{USERNAME} archived:false", "involved"),
    ]
    items: dict[str, dict] = {}
    for query, scope in queries:
        for raw in search_issues(query):
            entry = normalize(raw, scope)
            known = items.get(entry["url"])
            if known is None:
                items[entry["url"]] = entry
            elif scope == "review_requested":
                known["review_requested"] = True
            elif known["scope"] == "involved" and scope == "authored":
                known["scope"] = "authored"
    for entry in items.values():
        entry.setdefault("review_requested", entry["scope"] == "review_requested")
    return items


def activity(entry: dict, since: datetime) -> dict:
    """New comments and reviews inside the window, oldest first."""
    repo, number = entry["repo"], entry["number"]
    comments = api_get(f"repos/{repo}/issues/{number}/comments",
                       since=utc_param(since), per_page=100) or []
    events = []
    for comment in comments:
        created = parse_ts(comment.get("created_at"))
        if created and created > since:
            events.append({"at": created,
                           "who": (comment.get("user") or {}).get("login", "?"),
                           "text": snippet(comment.get("body"))})
    reviews = []
    if entry["kind"] == "pr":
        for review in api_get(f"repos/{repo}/pulls/{number}/reviews", per_page=100) or []:
            submitted = parse_ts(review.get("submitted_at"))
            state = (review.get("state") or "").lower()
            body = snippet(review.get("body"))
            if submitted and submitted > since and (state in ("approved", "changes_requested", "dismissed") or body):
                reviews.append({"at": submitted,
                                "who": (review.get("user") or {}).get("login", "?"),
                                "state": state, "text": body})
        for comment in api_get(f"repos/{repo}/pulls/{number}/comments",
                               since=utc_param(since), per_page=100) or []:
            created = parse_ts(comment.get("created_at"))
            if created and created > since:
                reviews.append({"at": created,
                                "who": (comment.get("user") or {}).get("login", "?"),
                                "state": "inline", "text": snippet(comment.get("body"))})
    events.sort(key=lambda e: e["at"])
    reviews.sort(key=lambda e: e["at"])
    return {"comments": events, "reviews": reviews}


def pr_health(entry: dict) -> dict | None:
    """Mechanical PR health: failing checks and real merge conflicts.

    GitHub computes mergeable_state in the background, so the first read can be
    ``unknown``; re-read once before concluding. Only ``dirty`` (a real
    conflict) is an alert — ``blocked`` just means waiting on review or CI.
    """
    repo, number = entry["repo"], entry["number"]
    detail = None
    for attempt in range(2):
        try:
            detail = api_get(f"repos/{repo}/pulls/{number}")
        except DigestError:
            return None
        if not detail:
            return None
        if (detail.get("mergeable_state") or "").lower() != "unknown":
            break
        if attempt == 0:
            time.sleep(3)
    sha = ((detail.get("head") or {}).get("sha")) or ""
    failing: list[str] = []
    if sha:
        try:
            runs = api_get(f"repos/{repo}/commits/{sha}/check-runs", per_page=100) or {}
            for run in runs.get("check_runs", []):
                if (run.get("conclusion") or "").lower() in ("failure", "timed_out", "error"):
                    failing.append(run.get("name") or "?")
        except DigestError:
            pass
    return {"mergeable_state": (detail.get("mergeable_state") or "").lower(),
            "failing": failing[:4], "failing_total": len(failing)}


# ---------------------------------------------------------------- 汇总

def build(items: dict[str, dict], since: datetime, now: datetime,
          watermarks: dict[str, str]) -> tuple[dict, dict[str, str]]:
    new_watermarks = dict(watermarks)
    rows: dict[str, list[tuple[str, str, str]]] = {"action": [], "changes": [], "other": []}
    waiting: list[tuple[float, str, str]] = []
    counts = {"open_pr": 0, "open_issue": 0, "involved": 0}
    health_budget = MAX_PR_HEALTH

    def add(section: str, entry: dict, detail: str) -> None:
        rows[section].append((entry["kind"], link(entry), detail))

    for entry in items.values():
        if entry["state"] == "open":
            if entry["scope"] == "authored":
                counts["open_pr" if entry["kind"] == "pr" else "open_issue"] += 1
            else:
                counts["involved"] += 1

        mark = parse_ts(watermarks.get(entry["url"]))
        window_start = max(since, mark) if mark else since
        active = bool(entry["updated_at"] and entry["updated_at"] > window_start)
        reported = False

        if entry["merged_at"] and entry["merged_at"] > window_start:
            add("changes", entry, "已合并 🎉")
            reported = True
        elif entry["closed_at"] and entry["closed_at"] > window_start and entry["state"] == "closed":
            reason = entry.get("state_reason") or ""
            why = {"completed": "已完成", "not_planned": "不再计划", "duplicate": "重复"}.get(reason, reason)
            add("changes", entry, f"已关闭{'（' + why + '）' if why else ''}")
            reported = True
        if entry["created_at"] and entry["created_at"] > window_start:
            add("other", entry, f"新开于 {fmt(entry['created_at'])}")
            reported = True

        latest_activity = entry["updated_at"]
        if active:
            acts = activity(entry, window_start)
            others = [e for e in acts["comments"] if e["who"].lower() != USERNAME.lower()]
            mine = [e for e in acts["comments"] if e["who"].lower() == USERNAME.lower()]
            reviews = [r for r in acts["reviews"] if r["who"].lower() != USERNAME.lower()]
            for event in acts["comments"] + acts["reviews"]:
                if event["at"] > (latest_activity or since):
                    latest_activity = event["at"]
            if others or reviews:
                last_other = max(e["at"] for e in others + reviews)
                answered = any(m["at"] > last_other for m in mine)
                parts = []
                if others:
                    who = sorted({e["who"] for e in others})
                    parts.append(f"{len(others)} 条新回复（{'、'.join('@' + md_escape(w) for w in who[:3])}）")
                    parts.append(f"最新：「{others[-1]['text']}」")
                for review in reviews:
                    tag = {"approved": "批准", "changes_requested": "要求修改", "dismissed": "撤销评审",
                           "commented": "评审意见", "inline": "行内评论"}.get(review["state"], "评审")
                    parts.append(f"@{md_escape(review['who'])} {tag}：「{review['text']}」")
                add("other" if answered else "action", entry, "；".join(parts))
                new_watermarks[entry["url"]] = utc_param(last_other)
                reported = True

        health_tags: list[str] = []
        if entry["state"] == "open":
            if entry.get("review_requested"):
                add("action", entry, "请求你评审")
                reported = True
            elif entry["kind"] == "pr" and entry["scope"] == "authored" and health_budget > 0:
                health_budget -= 1
                health = pr_health(entry)
                if health:
                    if health["failing"]:
                        health_tags.append(f"CI 失败 {health['failing_total']} 项（{'、'.join(md_escape(n) for n in health['failing'])}）")
                    if health["mergeable_state"] == "dirty":
                        health_tags.append("有合并冲突")
            if health_tags and active:
                # 只有本轮有动静的 PR 才告警；长期静止的冲突/CI 状态折叠进等待清单
                add("action", entry, "、".join(health_tags))
                reported = True
            elif active and not reported:
                add("other", entry, "有更新，但没有新回复")
                reported = True
            if not reported:
                days = (now - (entry["updated_at"] or now)).days
                tags = (" · " + " · ".join(health_tags)) if health_tags else ""
                waiting.append((days, entry["kind"], f"{link(entry)} {grey(f'· {days} 天未更新{tags}')}"))
        if latest_activity and latest_activity > (parse_ts(new_watermarks.get(entry["url"])) or since):
            new_watermarks[entry["url"]] = utc_param(latest_activity)

    waiting.sort(key=lambda row: -row[0])
    return {"rows": rows, "waiting": waiting, "counts": counts}, new_watermarks


# ---------------------------------------------------------------- 飞书卡片

SECTIONS = (("action", "🔴 需要你处理"), ("changes", "🟢 状态变化"), ("other", "💬 其他新动态"))
KIND_LABEL = {"pr": "Pull Request", "issue": "Issue"}


def _div(content: str) -> dict:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _grouped(rows: list, kind_index: int = 0) -> list[tuple[str, list]]:
    """Split a section into its Pull Request and Issue halves, PR first."""
    return [(kind, [row for row in rows if row[kind_index] == kind]) for kind in ("pr", "issue")]


def render_card(summary: dict, since: datetime, now: datetime) -> dict:
    rows, waiting, counts = summary["rows"], summary["waiting"], summary["counts"]
    changed = sum(len(rows[key]) for key, _ in SECTIONS)
    template = "red" if rows["action"] else ("green" if changed else "blue")

    elements: list[dict] = [_div(
        f"**开放 PR {counts['open_pr']} · 开放 Issue {counts['open_issue']} · 参与他人 {counts['involved']}**"
        f"\n{grey(f'本轮 {changed} 项变化 · 窗口 {fmt(since)} → {fmt(now)}')}"
    )]
    for key, title in SECTIONS:
        section = rows[key]
        if not section:
            continue
        elements.append({"tag": "hr"})
        elements.append(_div(f"**{title}**"))
        for kind, group in _grouped(section):
            if not group:
                continue
            elements.append(_div(f"**{KIND_LABEL[kind]}** {grey(f'· {len(group)} 项')}"))
            for _, head, detail in group:
                elements.append(_div(f"{head}\n{grey('↳ ' + detail)}"))
    if waiting:
        elements.append({"tag": "hr"})
        elements.append(_div(f"**⚪️ 仍在等待** {grey('· 按未更新天数排序')}"))
        for kind, group in _grouped(waiting, 1):
            if not group:
                continue
            elements.append(_div(f"**{KIND_LABEL[kind]}** {grey(f'· {len(group)} 项')}"))
            for _, _, line in group:
                elements.append(_div(line))
    if not changed and not waiting:
        elements.append({"tag": "hr"})
        elements.append(_div("今天没有任何 PR / Issue 动态 🎉"))

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {"template": template,
                   "title": {"tag": "plain_text", "content": f"📊 GitHub 进展速览 · {fmt(now)}"}},
        "elements": elements,
    }


def _post_json(url: str, payload: dict, headers: dict | None = None) -> dict:
    request = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
                      headers={"Content-Type": "application/json; charset=utf-8", **(headers or {})})
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8", "replace") or "{}")
    except HTTPError as exc:
        raise DigestError(f"飞书 API HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}") from exc
    except URLError as exc:
        raise DigestError(f"飞书 API 请求失败: {exc.reason}") from exc


def send_card(card: dict, target: str) -> None:
    """Send to a group (oc_…) or a DM (ou_…) through the Feishu app."""
    app_id, app_secret = os.environ.get("FEISHU_APP_ID"), os.environ.get("FEISHU_APP_SECRET")
    if not (app_id and app_secret):
        raise DigestError("--send 需要 FEISHU_APP_ID / FEISHU_APP_SECRET")
    auth = _post_json(FEISHU_TOKEN_URL, {"app_id": app_id, "app_secret": app_secret})
    token = auth.get("tenant_access_token")
    if not token:
        raise DigestError(f"飞书取 token 失败: {auth.get('msg') or auth}")
    receive_type = "open_id" if target.startswith("ou_") else "chat_id"
    result = _post_json(
        f"{FEISHU_MESSAGE_URL}?receive_id_type={receive_type}",
        {"receive_id": target, "msg_type": "interactive",
         "content": json.dumps(card, ensure_ascii=False)},
        headers={"Authorization": f"Bearer {token}"},
    )
    if result.get("code") != 0:
        raise DigestError(f"飞书发卡片失败: {result.get('msg') or result}")
    data = result.get("data") or {}
    print(f"[feishu] sent message_id={data.get('message_id')} chat_id={data.get('chat_id')}")


def failure_card(error: str, now: datetime) -> dict:
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "grey",
                   "title": {"tag": "plain_text", "content": f"⚠️ GitHub 速览失败 · {fmt(now)}"}},
        "elements": [_div(md_escape(error)[:800])],
    }


# ---------------------------------------------------------------- 状态 / 入口

def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="GitHub 进展速览 → 飞书卡片")
    parser.add_argument("--state", default=".state/digest.json", help="状态文件（上次运行时间 + 每条目水位）")
    parser.add_argument("--since", help="窗口起点 ISO 时间（给了就不写状态）")
    parser.add_argument("--dry-run", action="store_true", help="不写状态")
    parser.add_argument("--send", action="store_true", help="发到飞书")
    parser.add_argument("--target", default=os.environ.get("FEISHU_DIGEST_TARGET", DEFAULT_TARGET),
                        help="群 chat_id（oc_…）或用户 open_id（ou_…）")
    args = parser.parse_args()

    state_path = Path(args.state)
    now = datetime.now(TZ)
    state = load_state(state_path)
    if args.since:
        since = parse_ts(args.since)
        if not since:
            print(f"ERROR: --since 无法解析 {args.since!r}", file=sys.stderr)
            return 1
        write_state = False
    else:
        since = parse_ts(state.get("last_run_at")) or now - timedelta(days=1)
        write_state = not args.dry_run

    try:
        items = collect(since)
        summary, watermarks = build(items, since, now, state.get("watermarks") or {})
        card = render_card(summary, since, now)
    except (DigestError, RuntimeError, KeyError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if args.send:
            try:
                send_card(failure_card(str(exc), now), args.target)
            except DigestError as send_exc:
                print(f"ERROR: {send_exc}", file=sys.stderr)
        return 1

    if args.send:
        send_card(card, args.target)
    else:
        print(json.dumps(card, ensure_ascii=False, indent=2))
    if write_state:
        save_state(state_path, {"last_run_at": now.isoformat(), "watermarks": watermarks})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
