#!/usr/bin/env python3
"""
The Overmind robot: the voice studio for Iván's work-Slack-digest podcast.

In plain words: it runs in the same GitHub routine as the morning briefing robot and works
the same way, but reads a different Notion database and publishes to a separate podcast
feed (overmind/feed.xml), so it shows up as its own show in the podcast app. Each time it:
  1. asks Notion "is there an Overmind episode marked 'Script ready'?"
     (today's or yesterday's, so a late one still gets voiced)
  2. if yes, reads the 'Audio script' part of the page and voices it with its OWN designed
     Gemini voice ("Overmind, sardonic machine"), Edge backup voice if Gemini fails
  3. adds the MP3 to The Overmind feed
  4. marks the Notion row as 'Voiced' with a link to the episode

Commands (used by the GitHub workflow):
  check              -> is an episode waiting? (writes found=true/false; never fails the run)
  build --site DIR   -> voice it and update the The Overmind feed
  mark               -> tell Notion it worked
  note --message TXT -> leave an error note on the waiting episode
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import secrets
import sys
from email.utils import format_datetime
from pathlib import Path

# Reuse the briefing robot: same Notion access, same script format, same voices.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from briefing_robot import (  # noqa: E402
    MADRID, chunk_sections, gh_output, hms, log, notion, page_title, parse_script,
    read_blocks, site_url, voice_all, write_mp3,
)

# ---------------------------------------------------------------- settings
DIGEST_DATABASE_ID = os.environ.get("DIGEST_DATABASE_ID") or "429df18fb64081af8663d7279576d7ea"
FEED_DIR = "overmind"
FEED_TITLE = os.environ.get("DIGEST_PODCAST_TITLE") or "The Overmind"
DIGEST_VOICE = os.environ.get("OVERMIND_VOICE") or "design:Overmind, sardonic machine"
DIGEST_EDGE_VOICE = os.environ.get("OVERMIND_EDGE_VOICE") or "en-US-ChristopherNeural"  # deep, authoritative backup
KEEP_EPISODES = 30
RESULT_FILE = Path("digest_result.json")


# ---------------------------------------------------------------- Notion
def find_ready_episode() -> dict | None:
    """Oldest episode still 'Script ready', dated today or yesterday (older ones are never voiced)."""
    res = notion("POST", f"/databases/{DIGEST_DATABASE_ID}/query", json={
        "filter": {"property": "Status", "select": {"equals": "Script ready"}},
        "sorts": [{"property": "Date", "direction": "ascending"}],
        "page_size": 10})
    today = dt.datetime.now(MADRID).date()
    for page in res["results"]:
        date = (page["properties"].get("Date") or {}).get("date")
        if not date:
            continue
        d = dt.date.fromisoformat(date["start"][:10])
        if today - dt.timedelta(days=1) <= d <= today:
            return page
    return None


# ---------------------------------------------------------------- podcast
def write_feed(folder: Path, episodes: list[dict]) -> None:
    base = site_url() + FEED_DIR + "/"
    items = []
    for e in episodes:
        items.append(f"""    <item>
      <title>{html.escape(e["title"], quote=False)}</title>
      <description>{html.escape(e["description"], quote=False)}</description>
      <guid isPermaLink="false">{e['guid']}</guid>
      <pubDate>{e['pub_date']}</pubDate>
      <enclosure url="{base}{e['file']}" length="{e['bytes']}" type="audio/mpeg"/>
      <itunes:duration>{hms(e['seconds'])}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>
    </item>""")
    now = format_datetime(dt.datetime.now(dt.timezone.utc))
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{html.escape(FEED_TITLE, quote=False)}</title>
    <link>{base}</link>
    <atom:link href="{base}feed.xml" rel="self" type="application/rss+xml"/>
    <description>A private, spoken digest of selected channels. Not listed in podcast directories.</description>
    <language>en</language>
    <lastBuildDate>{now}</lastBuildDate>
    <itunes:author>Claude</itunes:author>
    <itunes:image href="{base}cover.png"/>
    <itunes:category text="Business"/>
    <itunes:explicit>false</itunes:explicit>
    <itunes:block>Yes</itunes:block>
{chr(10).join(items)}
  </channel>
</rss>
"""
    (folder / "feed.xml").write_text(feed, encoding="utf-8")


def add_episode(site: Path, repo_root: Path, pcm: bytes, title: str, description: str) -> tuple[str, float]:
    folder = site / FEED_DIR
    stamp = dt.datetime.now(MADRID)
    file = f"episodes/{stamp:%Y-%m-%d-%H%M%S}-{secrets.token_hex(3)}.mp3"
    seconds = write_mp3(pcm, folder / file)
    store = folder / "episodes.json"
    episodes = json.loads(store.read_text()) if store.exists() else []
    episodes.insert(0, {
        "title": title, "file": file, "guid": f"overmind-{stamp:%Y%m%d%H%M%S}-{len(episodes)}",
        "pub_date": format_datetime(stamp), "created": stamp.isoformat(),
        "bytes": (folder / file).stat().st_size, "seconds": seconds, "description": description,
    })
    for old in episodes[KEEP_EPISODES:]:
        (folder / old["file"]).unlink(missing_ok=True)
    episodes = episodes[:KEEP_EPISODES]
    store.write_text(json.dumps(episodes, indent=2, ensure_ascii=False))
    cover = repo_root / "assets" / "overmind-cover.png"
    if cover.exists():
        (folder / "cover.png").write_bytes(cover.read_bytes())
    write_feed(folder, episodes)
    (site / ".nojekyll").touch()
    return file, seconds


# ---------------------------------------------------------------- commands
def check() -> None:
    try:
        page = find_ready_episode()
    except Exception as e:                 # never let The Overmind break the briefing run
        log(f"The Overmind check failed: {e}")
        gh_output(found="false")
        return
    log(f"The Overmind episode waiting: {page_title(page)}" if page else "No The Overmind episode waiting.")
    gh_output(found="true" if page else "false")


def build(site: Path, repo_root: Path) -> None:
    page = find_ready_episode()
    if not page:
        log("No The Overmind episode waiting. Nothing to do.")
        gh_output(built="false")
        return
    title = page_title(page)
    sections = parse_script(read_blocks(page["id"]))
    if not sections:
        raise RuntimeError("Found the episode but no 'Audio script' section in the page body.")
    words = sum(len(p.split()) for s in sections for p in s["paragraphs"])
    chunks = chunk_sections(sections)
    log(f"'{title}': {len(sections)} sections, {words} words, {len(chunks)} voice requests")
    pcm, engine = voice_all(chunks, voice=DIGEST_VOICE, edge_voice=DIGEST_EDGE_VOICE)
    file, seconds = add_episode(site, repo_root, pcm, title,
                                f"A spoken digest. Voiced by {engine}.")
    result = {"page_id": page["id"], "url": site_url() + FEED_DIR + "/" + file,
              "engine": engine, "minutes": round(seconds / 60, 1), "words": words}
    RESULT_FILE.write_text(json.dumps(result))
    log(f"Done: {result}")
    gh_output(built="true")


def mark() -> None:
    r = json.loads(RESULT_FILE.read_text())
    note = f"Voiced {dt.datetime.now(MADRID):%d %b %H:%M} · {r['engine']} · {r['minutes']} min"
    notion("PATCH", f"/pages/{r['page_id']}", json={"properties": {
        "Status": {"select": {"name": "Voiced"}},
        "Episode URL": {"url": r["url"]},
        "Robot notes": {"rich_text": [{"text": {"content": note}}]}}})
    log("Notion updated.")


def note(message: str) -> None:
    page = find_ready_episode()
    if not page:
        return
    text = f"{dt.datetime.now(MADRID):%d %b %H:%M} problem: {message}"[:1900]
    notion("PATCH", f"/pages/{page['id']}", json={"properties": {
        "Robot notes": {"rich_text": [{"text": {"content": text}}]}}})


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    b = sub.add_parser("build"); b.add_argument("--site", required=True)
    sub.add_parser("mark")
    n = sub.add_parser("note"); n.add_argument("--message", required=True)
    args = ap.parse_args()
    if args.cmd == "check":
        check()
    elif args.cmd == "build":
        build(Path(args.site), Path(__file__).resolve().parent.parent)
    elif args.cmd == "mark":
        mark()
    elif args.cmd == "note":
        note(args.message)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"ERROR: {e}")
        sys.exit(1)
