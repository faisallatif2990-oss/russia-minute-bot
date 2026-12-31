#!/usr/bin/env python3
"""
India Minute — Telegram auto-news bot (FREE, no server).

Polls Indian news RSS feeds every run, dedupes by link and by headline,
and posts fresh breaking news to the Telegram channel.

Stdlib only — no pip installs, no paid service, no third-party bot.

Usage:
  TELEGRAM_BOT_TOKEN=... TELEGRAM_CHANNEL=@IndiaMinuteLive python3 bot.py
  python3 bot.py --dry-run            # print what WOULD be posted, send nothing
  python3 bot.py --max-posts 5        # cap posts per run (default 8)
  python3 bot.py --state state.json  # state file (default state.json)
  python3 bot.py --feeds feeds.json  # feed list (default feeds.json)

First run: the state file does not exist yet, so the bot SEEDS it — it marks
everything currently in the feeds as "already seen" and posts NOTHING.
That stops the channel being flooded with old news on day one.
From the second run on, only genuinely new items are posted.

State is a small JSON file (state.json) committed back to the repo by the
GitHub Actions workflow after every run, so dedupe survives between runs.
"""

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_FEEDS = os.path.join(BASE_DIR, "feeds.json")
DEFAULT_STATE = os.path.join(BASE_DIR, "state.json")
DEFAULT_MAX_POSTS = 8
# Only post items published within the last 2 hours — guards against a
# backlog flooding the channel if the bot was down for a while.
MAX_AGE = timedelta(hours=2)
# Keep seen-links for 7 days, then prune the state file.
STATE_TTL = timedelta(days=7)
# Telegram allows ~1 message/second to a channel; stay comfortably under it.
POST_DELAY_SECONDS = 1.2
USER_AGENT = "IndiaMinuteBot/1.0 (+https://t.me/IndiaMinuteLive)"

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
NON_ALNUM_RE = re.compile(r"[^a-z0-9 ]+")


def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')} UTC] {msg}", flush=True)


def clean_text(raw, limit=220):
    """Strip HTML, collapse whitespace, trim to a short summary."""
    if not raw:
        return ""
    text = TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = WS_RE.sub(" ", text).strip()
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0]
        text = cut + "…"
    return text


def norm_title(title):
    """Normalised title for cross-feed duplicate detection."""
    return NON_ALNUM_RE.sub("", (title or "").lower()).strip()


def item_key(link):
    return hashlib.sha256((link or "").strip().encode("utf-8")).hexdigest()[:16]


def parse_pubdate(raw):
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
        if dt is not None and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def fetch_feed(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = resp.read()
    root = ET.fromstring(data)
    items = []
    # RSS 2.0
    for el in root.findall(".//item"):
        title = (el.findtext("title") or "").strip()
        link = (el.findtext("link") or "").strip()
        desc = el.findtext("description") or ""
        pub = parse_pubdate(el.findtext("pubDate"))
        if title and link:
            items.append({"title": title, "link": link, "desc": desc, "pub": pub})
    # Atom fallback (entry/link[@href])
    if not items:
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for el in root.findall(".//a:entry", ns):
            title = (el.findtext("a:title", namespaces=ns) or "").strip()
            link_el = el.find("a:link", ns)
            link = (link_el.get("href") if link_el is not None else "") or ""
            desc = el.findtext("a:summary", namespaces=ns) or ""
            pub = parse_pubdate(el.findtext("a:updated", namespaces=ns))
            if title and link:
                items.append({"title": title, "link": link, "desc": desc, "pub": pub})
    return items


def load_state(path):
    if not os.path.exists(path):
        return None  # first run -> seed mode
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        log(f"WARNING: state file {path} unreadable, starting fresh (seed mode).")
        return None


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def prune_state(state, now):
    cutoff = (now - STATE_TTL).timestamp()
    seen = state.get("seen", {})
    state["seen"] = {k: v for k, v in seen.items() if v >= cutoff}
    return state


def format_post(item, source_name):
    title = html.escape(item["title"])
    summary = clean_text(item["desc"])
    if summary.lower() == item["title"].strip().lower():
        summary = ""  # some feeds repeat the headline as the description
    summary = html.escape(summary)
    link = html.escape(item["link"], quote=True)
    source = html.escape(source_name)
    parts = [f"<b>{title}</b>"]
    if summary:
        parts.append("")
        parts.append(summary)
    parts.append("")
    parts.append(f"📰 {source}")
    parts.append(f'🔗 <a href="{link}">Read full story</a>')
    return "\n".join(parts)


def send_telegram(token, channel, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": channel,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    body = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e)
        except ValueError:
            err = {"description": e.read().decode("utf-8", "replace")[:300]}
        desc = err.get("description", "")
        # Respect Telegram's flood control: wait and retry once.
        if e.code == 429:
            params = err.get("parameters", {})
            wait = int(params.get("retry_after", 30)) + 1
            log(f"Rate limited (429), waiting {wait}s and retrying once…")
            time.sleep(wait)
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.load(resp)
        raise RuntimeError(f"Telegram API {e.code}: {desc}") from e


def main():
    ap = argparse.ArgumentParser(description="India Minute auto-news bot")
    ap.add_argument("--feeds", default=DEFAULT_FEEDS)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--max-posts", type=int, default=DEFAULT_MAX_POSTS)
    ap.add_argument("--dry-run", action="store_true",
                    help="print what would be posted, send nothing, do not write state")
    args = ap.parse_args()

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    channel = os.environ.get("TELEGRAM_CHANNEL", "")
    if not args.dry_run and (not token or not channel):
        print("ERROR: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL env vars "
              "(or run with --dry-run).", file=sys.stderr)
        return 2

    with open(args.feeds, encoding="utf-8") as f:
        config = json.load(f)
    global USER_AGENT
    USER_AGENT = config.get("user_agent", USER_AGENT)
    if not args.dry_run:
        channel = channel or config.get("channel", "")
    feeds = config["feeds"]

    now = datetime.now(timezone.utc)
    state = load_state(args.state)
    seeding = state is None
    if seeding:
        state = {"seen": {}, "titles": {}}
        log("First run: SEED mode — marking current items as seen, posting nothing.")

    state = prune_state(state, now)
    seen = state.setdefault("seen", {})
    seen_titles = state.setdefault("titles", {})

    fresh = []
    for feed in feeds:
        try:
            items = fetch_feed(feed["url"])
        except Exception as e:
            log(f"Feed FAILED {feed['name']}: {type(e).__name__}: {e}")
            continue
        log(f"Feed OK {feed['name']}: {len(items)} items")
        for it in items:
            key = item_key(it["link"])
            if key in seen:
                continue
            if it["pub"] is not None and (now - it["pub"]) > MAX_AGE:
                # Too old to be "breaking" — mark seen so it never posts later.
                seen[key] = now.timestamp()
                continue
            fresh.append((it, feed["name"]))

    # Newest first; same story from several feeds -> keep only the first.
    fresh.sort(key=lambda p: (p[0]["pub"] or now), reverse=True)
    to_post = []
    posted_titles = set()
    for it, source in fresh:
        nt = norm_title(it["title"])
        if nt and (nt in seen_titles or nt in posted_titles):
            seen[item_key(it["link"])] = now.timestamp()
            continue
        to_post.append((it, source))
        posted_titles.add(nt)
        if len(to_post) >= args.max_posts:
            break

    if seeding:
        # Mark everything seen, post nothing.
        for it, _source in fresh:
            seen[item_key(it["link"])] = now.timestamp()
            nt = norm_title(it["title"])
            if nt:
                seen_titles[nt] = now.timestamp()
        if not args.dry_run:
            save_state(args.state, state)
        log(f"Seeded {len(seen)} links. Nothing posted.")
        return 0

    if not to_post:
        log("No new stories. Nothing to post.")
        if not args.dry_run:
            save_state(args.state, state)
        return 0

    log(f"{len(to_post)} new stor{'y' if len(to_post) == 1 else 'ies'} to post.")
    posted = 0
    for it, source in to_post:
        text = format_post(it, source)
        if args.dry_run:
            print("=" * 70)
            print(f"SOURCE: {source}")
            print(text)
            print("=" * 70)
        else:
            try:
                send_telegram(token, channel, text)
                log(f"Posted: {it['title'][:80]} ({source})")
                time.sleep(POST_DELAY_SECONDS)
            except Exception as e:
                log(f"FAILED to post '{it['title'][:60]}': {e}")
                continue
        seen[item_key(it["link"])] = now.timestamp()
        nt = norm_title(it["title"])
        if nt:
            seen_titles[nt] = now.timestamp()
        posted += 1

    if not args.dry_run:
        save_state(args.state, state)
        log(f"Done. Posted {posted}, state saved ({len(seen)} links tracked).")
    else:
        log(f"Done. Would post {posted} (dry run — nothing sent, state not saved).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
