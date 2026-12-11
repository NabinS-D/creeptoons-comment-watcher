#!/usr/bin/env python3
"""CreepToons comment watcher.

Sweeps the CreepToons Facebook Page every 10 minutes (GitHub Actions cron +
cron-job.org dispatch) and:
1. Adds 1 smart, humorous fun-fact/anecdote first-comment on any new post,
   video, or reel that does not yet have a Page comment.
2. Replies to top-level user comments in a natural, knowledgeable, human voice.
3. Supports up to 2 Page replies per user thread (initial reply + 1 final
   follow-up if the user replies back in that thread), then stops forever.

State is persisted by committing the state/ directory back to the repo after
each run.

Environment:
    FB_PAGE_TOKEN   (required) Page access token
    FB_PAGE_ID      (optional) defaults to 1170796379455586
    GEMINI_API_KEY  (required unless DRY_RUN=1 and no comments needed)
    DRY_RUN         "1" = report only, never POST to Facebook (default "1")
"""

import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

GRAPH = "https://graph.facebook.com/v27.0"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)

PAGE_ID = os.environ.get("FB_PAGE_ID", "1170796379455586")
TOKEN = os.environ.get("FB_PAGE_TOKEN", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"

WINDOW_DAYS = 30
MAX_FIRST_COMMENTS = 5
MAX_REPLIES = 15
MAX_REPLIES_PER_THREAD = 2
MAX_PAGES = 4
POSTS_PAGE_LIMIT = 25
COMMENTS_PAGE_LIMIT = 50
MAX_REPLIED_MEMORY = 2000
# Hidden-author comments: Facebook omits `from` on comments under privacy or
# integrity holds while keeping the text readable. Reply to link-free comments
# that contain actual words so short real questions aren't silently dropped.
HIDDEN_MIN_CHARS = 4
_HAS_URL = re.compile(r"https?://|www\.", re.IGNORECASE)
REQUEST_TIMEOUT = 25
GEMINI_RETRIES = 3
CTA_MEMORY = 5

STATE_DIR = Path(__file__).parent / "state"
STATE_FILE = STATE_DIR / "state.json"
REGISTRY_FILE = STATE_DIR / "posted_registry.json"
PUBLISHED_JSON = STATE_DIR / "published_posts.json"
PUBLISHED_MD = STATE_DIR / "PUBLISHED_POSTS.md"

CTA_VARIANTS = [
    "Follow CreepToons if you dare sleep tonight 🕯️",
    "More dark folklore tomorrow night 👻",
    "Follow before the lights go out 🌑",
    "New eerie tale drops daily 👀",
]

ANTI_SLOP = (
    "Never use these words or constructions: delve, unlock, unleash, game-changer, "
    "cutting-edge, harness, elevate, tapestry, realm, 'isn't just X, it's Y', "
    "'this changes everything', 'here's the thing'."
)


_ANTI_SLOP_RE = re.compile(
    r"\b(delve|unlock|unleash|game-changer|cutting-edge|harness|elevate|tapestry|realm)\b"
    r"|isn['’]t just\b.{1,60}\bit['’]s\b"
    r"|this changes everything"
    r"|here['’]s the thing"
    r"|it is wild that"
    r"|nature always surprises us"
    r"|thank you so much"
    r"|thanks so much"
    r"|that is such a fascinating point"
    r"|^\s*spot on\b",
    re.IGNORECASE,
)


class SweepError(Exception):
    pass


# ---------------------------------------------------------------- Graph API

def _request_json(req: urllib.request.Request, label: str) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode())
        except Exception:
            payload = {}
        err = (payload.get("error") or {})
        code = err.get("code")
        msg = err.get("message", str(e))
        if code in (190, 102, 10):
            raise SweepError(f"TOKEN/PERMISSION ERROR (code {code}): {msg}")
        if code == 4 or code == 17:
            raise SweepError(f"RATE LIMITED (code {code}): {msg}")
        raise SweepError(f"Graph API error on {label}: {msg}")
    except urllib.error.URLError as e:
        raise SweepError(f"Network error on {label}: {e}")


def graph(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    params = dict(params or {})
    params["access_token"] = TOKEN
    url = f"{GRAPH}/{path}?{urllib.parse.urlencode(params)}"
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    return _request_json(req, f"{method} /{path}")


def graph_paginated(path: str, params: dict | None = None, max_pages: int = MAX_PAGES, stop_if=None) -> list[dict]:
    items: list[dict] = []
    data = graph("GET", path, params=params)
    for page_idx in range(max_pages):
        batch = data.get("data", [])
        items.extend(batch)
        if stop_if and batch and stop_if(batch):
            break
        next_url = (data.get("paging") or {}).get("next")
        if not next_url or page_idx + 1 >= max_pages:
            break
        req = urllib.request.Request(next_url, method="GET")
        data = _request_json(req, f"GET {path} page {page_idx + 2}")
    return items


# ---------------------------------------------------------------- Gemini

def _clean_generated_text(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    # Strip Markdown formatting since Facebook comments render plain text.
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)
    text = re.sub(r"\s+\n", "\n", text).strip()
    return text


def _validate_generated_text(text: str, finish_reason: str) -> str | None:
    if finish_reason == "MAX_TOKENS":
        return "hit MAX_TOKENS (truncated output)"
    if len(text) < 12:
        return "too short"
    if text[-1] in (",", ";", ":", "-", "—"):
        return f"ends with incomplete punctuation ({text[-1]!r})"
    if _ANTI_SLOP_RE.search(text):
        return "matched banned AI-slop phrase"
    return None


def _call_gemini_once(prompt: str) -> tuple[str, str]:
    if not GEMINI_KEY:
        raise SweepError("GEMINI_API_KEY missing but a comment needs to be written")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.9, "maxOutputTokens": 800},
    }
    req = urllib.request.Request(
        f"{GEMINI_URL}?key={urllib.parse.quote(GEMINI_KEY)}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    last_err: Exception | None = None
    for attempt in range(GEMINI_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                out = json.loads(resp.read().decode())
            break
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt + 1 < GEMINI_RETRIES:
                time.sleep(2 ** (attempt + 1))
                continue
            raise SweepError(f"Gemini HTTP {e.code}: {e.reason}")
        except urllib.error.URLError as e:
            last_err = e
            if attempt + 1 < GEMINI_RETRIES:
                time.sleep(2 ** (attempt + 1))
                continue
            raise SweepError(f"Gemini network error: {last_err}")

    try:
        cand = out["candidates"][0]
        parts = cand["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
        finish_reason = cand.get("finishReason", "")
    except (KeyError, IndexError, TypeError):
        raise SweepError(f"Gemini returned no text: {json.dumps(out)[:300]}")
    return _clean_generated_text(text), finish_reason


def gemini(prompt: str) -> str:
    last_reason = "unknown"
    for attempt in range(2):
        extra = "" if attempt == 0 else (
            "\n\nIMPORTANT RETRY NOTE: Previous draft failed quality check "
            f"({last_reason}). Do NOT start with 'Spot on', 'Thank you so much', "
            "or 'Thanks so much'. Start directly with a fresh point in 1–2 "
            "complete, natural plain-text sentences."
        )
        text, finish_reason = _call_gemini_once(prompt + extra)
        reason = _validate_generated_text(text, finish_reason)
        if not reason:
            return text
        last_reason = reason
    raise SweepError(f"Gemini output failed validation after retry: {last_reason}")


VOICE_RULES = f"""You run "CreepToons" on Facebook and write comments like a sharp, witty human
who knows dark history, folklore, and eerie mysteries inside out — NEVER like an
AI chatbot. Tone: intriguing, slightly spooky, playful dark humor, conversational,
clearly knowledgeable without sounding arrogant or lecturing.
PLAIN TEXT ONLY: Facebook comments do NOT render Markdown — never use *asterisks*,
#hashes, backticks, or underscores. 1–2 crisp sentences (max 35–45 words total) with
0–2 emojis where natural. Share ONE eerie detail, historical tidbit, or sharp
question tied directly to the post — ONLY state facts you are sure of. {ANTI_SLOP}
BANNED AI CLICHÉS: vary your openings every single time — never repeat cliché
openers like empty praise or robotic compliments. Never address someone by a
guessed first name when Commenter is "a reader".
Never mention view counts, "viral", or that content is reposted."""


def write_comment(caption: str, cta: str) -> str:
    caption = (caption or "")[:600] or "(no caption — judge from context)"
    prompt = f"""{VOICE_RULES}

Write ONE standalone first-comment on this new CreepToons post. It is NOT a
greeting and NOT a welcome — never say "welcome", "glad you're here", or address
anyone. Open immediately with an eerie historical detail, creepy question, or
sharp dark-humor aside tied to this exact post. Smart, human, playful — 1–2
short sentences total, plain text. End naturally with this follow line: "{cta}"

Post caption:
\"\"\"{caption}\"\"\"

Reply with ONLY the comment text."""
    return gemini(prompt)


def write_reply(
    caption: str,
    user_comment: str,
    commenter_name: str,
    thread_history: list[tuple[str, str]] | None = None,
    reply_turn: int = 1,
) -> str:
    caption = (caption or "")[:400] or "(no caption)"
    user_comment = (user_comment or "")[:400]
    history_block = ""
    if thread_history:
        formatted = "\n".join(f"- {who}: \"{msg[:220]}\"" for who, msg in thread_history[-4:])
        history_block = f"\nEarlier messages in this thread (do NOT repeat facts you already used):\n{formatted}\n"

    turn_note = (
        "This is your FINAL follow-up reply in this thread (turn 2 of 2). Acknowledge "
        "their new reply casually like a real person continuing a chat, add one quick "
        "smart detail or humorous aside, and wrap cleanly."
        if reply_turn >= 2
        else "This is your first reply to them. Engage directly with what they wrote — "
        "smart, witty, conversational, zero bot stiffness."
    )

    if re.search(r"\w", user_comment):
        task = f"""Reply to this Facebook comment as CreepToons. {turn_note}
Base your reply FIRST on the commenter's own words — answer their question, joke
back, or build on their point without talking down to them. Use the post caption
only as background context. Match their language (if they write in Hindi/Hinglish/
other, reply naturally in that same language). Do NOT force any "follow our page"
CTA onto the end of a reply — keep it 100% natural human conversation (1–2 tight
sentences)."""
        comment_block = f"Commenter: {commenter_name}\nTheir latest message: \"{user_comment}\""
    else:
        # Reaction-only comment: sticker, GIF, photo, or emoji with no words.
        task = f"""The commenter posted NO words — only a reaction (sticker, GIF,
photo, or emoji). NEVER pretend they wrote words or say "Haha true". Give a
short, warm human nod to their reaction plus ONE clever bite-sized eerie
detail or funny aside tied to the post. No "follow us" CTA spam — 1–2 tight
sentences."""
        comment_block = f"Commenter: {commenter_name}\nTheir latest message: (reaction only — no text)"

    prompt = f"""{VOICE_RULES}

{task}
{history_block}
{comment_block}

Post caption for background context:
\"\"\"{caption}\"\"\"

Reply with ONLY the reply text."""
    return gemini(prompt)


# ---------------------------------------------------------------- State

def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def pick_cta(state: dict) -> str:
    recent = state.get("recent_ctas", [])
    fresh = [c for c in CTA_VARIANTS if c not in recent]
    if not fresh:
        fresh = CTA_VARIANTS[:]
        state["recent_ctas"] = []
    cta = random.choice(fresh)
    state["recent_ctas"] = (recent + [cta])[-CTA_MEMORY:]
    return cta


def render_published_md(published_list, stats, activity) -> str:
    first, replies, hidden, errors = stats
    lines = [
        "# CreepToons — Published Posts Dashboard",
        "",
        f"_Auto-generated by the comment-watcher sweep. Latest run (UTC): "
        f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} — "
        f"first comments: {first} | replies: {replies} | hidden skipped: {hidden} | errors: {errors}_",
        "",
        f"## Published posts & reels (last {WINDOW_DAYS} days)",
        "",
        "| Post / Reel | Published (UTC) | Type | Page first-comment | Top-level comments |",
        "|---|---|---|---|---|",
    ]
    for p in published_list:
        cap = p["caption"].replace("|", "/") or "(no caption)"
        link = f"[{cap}]({p['permalink']})" if p["permalink"] else cap
        created = p["created_time"].replace("T", " ")[:16]
        fc = "yes" if p["page_first_comment"] else ("—" if not p["scanned"] else "NO")
        lines.append(f"| {link} | {created} | {p['kind']} | {fc} | {p['top_level_comments']} |")

    lines += ["", "## Recent user comments (newest per post, max 5)", ""]
    any_comments = False
    for p in published_list:
        for uc in p["user_comments"]:
            any_comments = True
            when = uc["created_time"].replace("T", " ")[:16]
            msg = uc["message"].replace("\n", " ").replace("|", "/")
            lines.append(f"- `{when}` **{uc['name'] or '(hidden)'}** on {p['kind']} {p['id']}: {msg}")
    if not any_comments:
        lines.append(f"- (none in the last {WINDOW_DAYS} days)")

    lines += ["", "## Watcher activity log (latest 20 actions)", ""]
    if not activity:
        lines.append("- (no actions recorded yet)")
    for a in activity:
        ts = a.get("ts", "")[:16].replace("T", " ")
        kind = "FIRST COMMENT" if a.get("type") == "first_comment" else "REPLY"
        text = (a.get("text") or "").replace("\n", " ")
        lines.append(f"- `{ts}` **{kind}** on `{a.get('target', '')}`: {text}")

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- Sweep

def _parse_dt(dt_str: str) -> datetime | None:
    if not dt_str:
        return None
    try:
        return datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        try:
            dt = datetime.fromisoformat(dt_str)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def created_within(dt_str: str) -> bool:
    dt = _parse_dt(dt_str)
    if dt is None:
        return False
    return dt >= datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)


def seed_state(state: dict, registry: list[dict]) -> None:
    first_commented = state.setdefault("first_commented_posts", {})
    replied_ids = state.setdefault("replied_comment_ids", {})
    state.setdefault("thread_reply_counts", {})
    if not state.get("_seeded_v2"):
        for entry in registry:
            tgt = entry.get("target")
            if not tgt:
                continue
            cid = entry.get("comment_id") or "seeded"
            if entry.get("type") == "first_comment":
                first_commented.setdefault(tgt, cid)
            elif entry.get("type") == "reply":
                replied_ids.setdefault(tgt, cid)
        state["_seeded_v2"] = True


def _trim_dict(d: dict, limit: int = MAX_REPLIED_MEMORY) -> None:
    if len(d) > limit:
        excess = len(d) - limit
        for k in list(d.keys())[:excess]:
            del d[k]


def _is_eligible_comment(msg: str, frm: dict) -> tuple[bool, bool]:
    """Return (eligible, was_hidden_skipped)."""
    frm_id = (frm or {}).get("id")
    if frm_id:
        return True, False
    cleaned = (msg or "").strip()
    if len(cleaned) < HIDDEN_MIN_CHARS or not re.search(r"\w", cleaned) or _HAS_URL.search(cleaned):
        return False, True
    return True, False


def _format_speaker(frm: dict) -> str:
    frm_id = (frm or {}).get("id")
    if frm_id == PAGE_ID:
        return "CreepToons"
    return (frm or {}).get("name") or "Reader"


def main() -> int:
    if not TOKEN:
        print("FATAL: FB_PAGE_TOKEN not set")
        return 2

    print(f"=== CreepToons sweep | DRY_RUN={DRY_RUN} | {datetime.now(timezone.utc).isoformat()}")

    me = graph("GET", "me", {"fields": "id,name"})
    if me.get("id") != PAGE_ID:
        print(f"FATAL: token resolves to {me.get('id')} ({me.get('name')}), expected {PAGE_ID}")
        return 2
    print(f"[health] OK: {me.get('name')} ({me.get('id')})")

    items: dict[str, dict] = {}
    for kind, edge in (("post", "posts"), ("reel", "video_reels")):
        fields = "id,permalink_url,created_time,message,description" if kind == "reel" \
            else "id,permalink_url,created_time,message"
        try:
            batch = graph_paginated(
                f"{PAGE_ID}/{edge}",
                {"fields": fields, "limit": POSTS_PAGE_LIMIT},
                stop_if=lambda rows: all(not created_within(r.get("created_time", "")) for r in rows),
            )
        except SweepError as e:
            print(f"[warn] could not list {edge}: {e}")
            continue
        for it in batch:
            # /posts and /video_reels return one reel under different ids
            # (post id vs bare video id); they share only the video id inside
            # their /reel/ permalink. Dedupe on that; /posts wins (canonical
            # id + absolute permalink). Reels are identified by permalink,
            # not by which edge they came from.
            if "/reel/" in (it.get("permalink_url") or ""):
                it["_kind"] = "reel"
            else:
                it["_kind"] = kind
            reel_match = re.search(r"/reel/(\d+)", it.get("permalink_url") or "")
            key = reel_match.group(1) if reel_match else it["id"].split("_", 1)[-1]
            link = it.get("permalink_url") or ""
            if link.startswith("/"):
                it["permalink_url"] = f"https://www.facebook.com{link}"
            items.setdefault(key, it)

    recent = [it for it in items.values() if created_within(it.get("created_time", ""))]
    recent.sort(key=lambda x: x.get("created_time", ""), reverse=True)
    print(f"[items] {len(items)} fetched, {len(recent)} within {WINDOW_DAYS} days")

    state = load_json(STATE_FILE, {"recent_ctas": []})
    registry = load_json(REGISTRY_FILE, [])
    seed_state(state, registry)
    first_commented = state["first_commented_posts"]
    replied_ids = state["replied_comment_ids"]
    thread_counts = state["thread_reply_counts"]
    thread_last_ts = state.setdefault("thread_last_reply", {})

    posted_first, posted_replies, hidden, errors = 0, 0, 0, 0
    actions: list[str] = []

    def caption_of(it: dict) -> str:
        return it.get("message") or it.get("description") or ""

    # --- published posts ledger (kept in sync every sweep) ---
    published: dict[str, dict] = {}
    for it in items.values():
        published[it["id"]] = {
            "id": it["id"],
            "kind": it.get("_kind", "post"),
            "created_time": it.get("created_time", ""),
            "permalink": it.get("permalink_url", ""),
            "caption": caption_of(it)[:140],
            "scanned": False,
            "page_first_comment": it["id"] in first_commented,
            "top_level_comments": 0,
            "user_comments": [],
        }

    def post_reply_to_target(
        cap: str,
        target_id: str,
        target_msg: str,
        target_name: str,
        thread_key: str,
        next_count: int,
        thread_history: list[tuple[str, str]],
    ) -> bool:
        nonlocal posted_replies, errors
        if target_id in replied_ids:
            return False
        try:
            text = write_reply(
                cap,
                target_msg,
                target_name,
                thread_history=thread_history,
                reply_turn=next_count,
            )
        except SweepError as e:
            print(f"[warn] gemini reply to {target_id}: {e}")
            errors += 1
            return False
        if DRY_RUN:
            actions.append(f"REPLY (turn {next_count}/2) to {target_name} on {target_id}:\n    {text}")
        else:
            try:
                res = graph("POST", f"{target_id}/comments", body={"message": text})
            except SweepError as e:
                print(f"[warn] post reply to {target_id}: {e}")
                errors += 1
                return False
            now_iso = datetime.now(timezone.utc).isoformat()
            actions.append(
                f"REPLY (turn {next_count}/2) to {target_name} on {target_id} (id {res.get('id')}):\n    {text}"
            )
            replied_ids[target_id] = res.get("id") or "posted"
            thread_counts[thread_key] = next_count
            thread_last_ts[thread_key] = now_iso
            registry.append({
                "ts": now_iso,
                "type": "reply",
                "target": target_id,
                "thread_key": thread_key,
                "turn": next_count,
                "comment_id": res.get("id"),
                "text": text,
            })
        posted_replies += 1
        time.sleep(2)
        return True

    try:
        for it in recent:
            if posted_first >= MAX_FIRST_COMMENTS and posted_replies >= MAX_REPLIES:
                break
            iid = it["id"]
            cap = caption_of(it)
            try:
                comments = graph_paginated(
                    f"{iid}/comments",
                    {
                        "fields": "id,from{id,name},message,created_time",
                        "filter": "toplevel",
                        "limit": COMMENTS_PAGE_LIMIT,
                    },
                )
            except SweepError as e:
                print(f"[warn] comments for {iid}: {e}")
                errors += 1
                continue

            page_commented = (iid in first_commented) or any(
                (c.get("from") or {}).get("id") == PAGE_ID for c in comments
            )
            pub = published.get(iid)
            if pub is not None:
                pub["scanned"] = True
                pub["page_first_comment"] = pub["page_first_comment"] or page_commented
                pub["top_level_comments"] = len(comments)
                pub["user_comments"] = [
                    {
                        "name": (c.get("from") or {}).get("name", "") or "(hidden)",
                        "message": (c.get("message") or "(no text)")[:140],
                        "created_time": c.get("created_time", ""),
                    }
                    for c in comments
                    if (c.get("from") or {}).get("id") != PAGE_ID
                ][-5:]

            # --- Pass 1: first comment when post has no Page comment yet
            if not page_commented and posted_first < MAX_FIRST_COMMENTS:
                cta = pick_cta(state)
                try:
                    text = write_comment(cap, cta)
                except SweepError as e:
                    print(f"[warn] gemini first-comment for {iid}: {e}")
                    errors += 1
                else:
                    if DRY_RUN:
                        actions.append(f"FIRST COMMENT on {it['_kind']} {iid}:\n    {text}")
                    else:
                        try:
                            res = graph("POST", f"{iid}/comments", body={"message": text})
                        except SweepError as e:
                            print(f"[warn] post first-comment on {iid}: {e}")
                            errors += 1
                        else:
                            now_iso = datetime.now(timezone.utc).isoformat()
                            actions.append(
                                f"FIRST COMMENT on {it['_kind']} {iid} (id {res.get('id')}):\n    {text}"
                            )
                            first_commented[iid] = res.get("id") or "posted"
                            if pub is not None:
                                pub["page_first_comment"] = True
                            registry.append({
                                "ts": now_iso,
                                "type": "first_comment",
                                "target": iid,
                                "comment_id": res.get("id"),
                                "text": text,
                            })
                    posted_first += 1
                    time.sleep(2)

            # --- Pass 2: replies in threads started by a user comment
            for c in comments:
                if posted_replies >= MAX_REPLIES:
                    break
                frm = c.get("from") or {}
                frm_id = frm.get("id")
                if frm_id == PAGE_ID:
                    continue
                c_msg = (c.get("message") or "").strip()
                eligible, hidden_skip = _is_eligible_comment(c_msg, frm)
                if not eligible:
                    if hidden_skip:
                        hidden += 1
                    continue

                thread_key = c["id"]
                if thread_counts.get(thread_key, 0) >= MAX_REPLIES_PER_THREAD:
                    continue

                try:
                    thread = graph_paginated(
                        f"{c['id']}/comments",
                        {
                            "fields": "id,from{id,name},message,created_time,parent{id}",
                            "filter": "stream",
                            "limit": COMMENTS_PAGE_LIMIT,
                        },
                    )
                except SweepError as e:
                    print(f"[warn] replies of {c['id']}: {e}")
                    errors += 1
                    continue

                thread.sort(key=lambda r: r.get("created_time", ""))
                page_replies = [r for r in thread if (r.get("from") or {}).get("id") == PAGE_ID]
                live_answered_parents = {
                    (r.get("parent") or {}).get("id")
                    for r in page_replies
                    if (r.get("parent") or {}).get("id")
                }
                answered_in_thread = sum(
                    1 for r in ([c] + thread)
                    if r["id"] in replied_ids or r["id"] in live_answered_parents
                )
                effective_replies = max(
                    len(page_replies),
                    thread_counts.get(thread_key, 0),
                    answered_in_thread,
                )
                if effective_replies >= MAX_REPLIES_PER_THREAD:
                    thread_counts[thread_key] = effective_replies
                    continue

                if effective_replies == 0:
                    if c["id"] in replied_ids or c["id"] in live_answered_parents:
                        continue
                    post_reply_to_target(
                        cap=cap,
                        target_id=c["id"],
                        target_msg=c_msg,
                        target_name=frm.get("name", "") or "a reader",
                        thread_key=thread_key,
                        next_count=1,
                        thread_history=[],
                    )
                else:
                    # Follow-up mode (turn 2 of 2): reply once more if the user
                    # replied back after our turn-1 reply and we haven't answered
                    # that specific message yet.
                    last_page_dt = max(
                        (dt for r in page_replies if (dt := _parse_dt(r.get("created_time", ""))) is not None),
                        default=None,
                    )
                    if last_page_dt is None:
                        # Fall back to local timestamp with 5s skew cushion if Graph lags.
                        st_dt = _parse_dt(thread_last_ts.get(thread_key, ""))
                        if st_dt is not None:
                            last_page_dt = st_dt - timedelta(seconds=5)
                    follow_ups = []
                    for r in thread:
                        r_frm = r.get("from") or {}
                        if r_frm.get("id") == PAGE_ID:
                            continue
                        if r["id"] in replied_ids or r["id"] in live_answered_parents:
                            continue
                        r_eligible, _ = _is_eligible_comment(r.get("message", ""), r_frm)
                        if not r_eligible:
                            continue
                        r_dt = _parse_dt(r.get("created_time", ""))
                        if last_page_dt is not None and r_dt is not None and r_dt <= last_page_dt:
                            continue
                        follow_ups.append(r)

                    if not follow_ups:
                        continue
                    target = max(follow_ups, key=lambda r: r.get("created_time", ""))
                    history = [(frm.get("name") or "Reader", c_msg)]
                    for r in thread:
                        if r["id"] == target["id"]:
                            break
                        msg = (r.get("message") or "").strip()
                        if msg:
                            history.append((_format_speaker(r.get("from") or {}), msg))
                    post_reply_to_target(
                        cap=cap,
                        target_id=target["id"],
                        target_msg=target.get("message", ""),
                        target_name=(target.get("from") or {}).get("name", "") or "a reader",
                        thread_key=thread_key,
                        next_count=2,
                        thread_history=history,
                    )

            # --- Pass 3: replies in threads rooted at the Page's own comments
            for c in comments:
                if posted_replies >= MAX_REPLIES:
                    break
                if (c.get("from") or {}).get("id") != PAGE_ID:
                    continue
                try:
                    thread = graph_paginated(
                        f"{c['id']}/comments",
                        {
                            "fields": "id,from{id,name},message,created_time,parent{id}",
                            "filter": "stream",
                            "limit": COMMENTS_PAGE_LIMIT,
                        },
                    )
                except SweepError as e:
                    print(f"[warn] replies of {c['id']}: {e}")
                    errors += 1
                    continue

                thread.sort(key=lambda r: r.get("created_time", ""))
                live_answered_parents = {
                    (r.get("parent") or {}).get("id")
                    for r in thread
                    if (r.get("from") or {}).get("id") == PAGE_ID and (r.get("parent") or {}).get("id")
                }
                by_partner: dict[str, list[dict]] = {}
                for r in thread:
                    r_frm = r.get("from") or {}
                    if r_frm.get("id") == PAGE_ID:
                        continue
                    r_eligible, hidden_skip = _is_eligible_comment(r.get("message", ""), r_frm)
                    if not r_eligible:
                        if hidden_skip:
                            hidden += 1
                        continue
                    partner_id = r_frm.get("id") or f"hidden:{r['id']}"
                    by_partner.setdefault(partner_id, []).append(r)

                for partner_id, partner_msgs in by_partner.items():
                    if posted_replies >= MAX_REPLIES:
                        break
                    thread_key = f"{c['id']}:{partner_id}"
                    answered_count = sum(
                        1 for r in partner_msgs
                        if r["id"] in replied_ids or r["id"] in live_answered_parents
                    )
                    effective_replies = max(thread_counts.get(thread_key, 0), answered_count)
                    if effective_replies >= MAX_REPLIES_PER_THREAD:
                        thread_counts[thread_key] = effective_replies
                        continue
                    unanswered = [
                        r for r in partner_msgs
                        if r["id"] not in replied_ids and r["id"] not in live_answered_parents
                    ]
                    if not unanswered:
                        continue
                    target = unanswered[-1]
                    history = [("CreepToons", (c.get("message") or "").strip())]
                    for r in thread:
                        if r["id"] == target["id"]:
                            break
                        r_frm = r.get("from") or {}
                        r_id = r_frm.get("id")
                        r_partner = r_id or f"hidden:{r['id']}"
                        if r_id == PAGE_ID or r_partner == partner_id:
                            msg = (r.get("message") or "").strip()
                            if msg:
                                history.append((_format_speaker(r_frm), msg))
                    post_reply_to_target(
                        cap=cap,
                        target_id=target["id"],
                        target_msg=target.get("message", ""),
                        target_name=(target.get("from") or {}).get("name", "") or "a reader",
                        thread_key=thread_key,
                        next_count=effective_replies + 1,
                        thread_history=history,
                    )
    finally:
        _trim_dict(first_commented)
        _trim_dict(replied_ids)
        _trim_dict(thread_counts)
        _trim_dict(thread_last_ts)
        save_json(STATE_FILE, state)
        if not DRY_RUN:
            save_json(REGISTRY_FILE, registry)

        # --- persist published posts ledger + dashboard (always, even in dry run)
        published_list = sorted(published.values(), key=lambda p: p["created_time"], reverse=True)
        save_json(PUBLISHED_JSON, {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "window_days": WINDOW_DAYS,
            "posts": published_list,
        })
        PUBLISHED_MD.write_text(
            render_published_md(
                published_list,
                (posted_first, posted_replies, hidden, errors),
                registry[-20:],
            ),
            encoding="utf-8",
        )

    print("\n=== SUMMARY ===")
    print(f"first comments: {posted_first} | replies: {posted_replies} | hidden skipped: {hidden} | errors: {errors}")
    if actions:
        print("\n".join(actions))
    else:
        print("nothing to do this sweep")
    if DRY_RUN:
        print("\n(DRY RUN — nothing was posted to Facebook)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SweepError as e:
        print(f"FATAL: {e}")
        sys.exit(2)
