#!/usr/bin/env python3
"""Daily refresh of the Wellington exhibitions guide.

What it does, in order:
1. Loads data/venues.json and data/exhibitions.json (the running list).
2. If ANTHROPIC_API_KEY is set, fetches each venue's exhibitions page and asks
   Claude to pull out current and upcoming shows as structured data. A venue's
   automatic entries are replaced only when its page was read successfully and
   returned at least one show, so a broken site never wipes good data.
3. Drops shows that have closed (Pacific/Auckland date), and undated shows that
   have not been seen for 45 days.
4. Writes data/exhibitions.json (state) and docs/data.json (what the site reads).

Without an API key, steps 1, 3 and 4 still run, so closed shows still drop off
every day and the page's "updated" date stays current.

Usage: python scripts/update.py [--no-fetch] [--only VENUE_ID ...]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
VENUES = ROOT / "data" / "venues.json"
STATE = ROOT / "data" / "exhibitions.json"
OUT = ROOT / "docs" / "data.json"
TZ = ZoneInfo("Pacific/Auckland")
MODEL = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-5"
STALE_DAYS = 45
MAX_CHARS = 80_000
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MEDIUMS = [
    "Painting", "Drawing", "Photography", "Printmaking", "Sculpture", "Ceramics",
    "Textiles", "Jewellery & objects", "Carving", "Video & digital", "Installation", "Mixed media",
]


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:50]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def parse_day(s: str | None) -> date | None:
    if s and ISO.match(s):
        try:
            return date.fromisoformat(s)
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------- fetching

def page_text(url: str) -> str:
    import requests
    from bs4 import BeautifulSoup

    r = requests.get(
        url,
        timeout=30,
        headers={"User-Agent": "Mozilla/5.0 (compatible; wellington-exhibitions-guide/1.0)"},
    )
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()
    for a in soup.find_all("a", href=True):
        href = urljoin(r.url, a["href"])
        if href.startswith("http"):
            a.replace_with(f"{a.get_text(' ', strip=True)} <{href}>")
    text = soup.get_text("\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if len(text) > MAX_CHARS:
        print(f"  note: page text cut from {len(text)} to {MAX_CHARS} characters")
        text = text[:MAX_CHARS]
    return text


SYSTEM = (
    "You read a Wellington, New Zealand art venue's web page and list the art "
    "exhibitions it shows. Use only facts on the page; never guess a date, title "
    "or artist. Answer in the requested JSON shape."
)

RULES = """Rules:
- Include exhibitions held at this venue that are on now or open within the next 60 days.
- Leave out shows that closed before today, shows at other venues or in other cities (touring, art fairs, offsite at other galleries), and events that are not exhibitions (talks, workshops, tours) unless the page calls it an exhibition or showing.
- Dates are ISO YYYY-MM-DD. Work out a missing year from today's date and the page. If only a month is known for the close, use the month's last day and set end_label like "Feb 2027". Use null when a date is not on the page.
- artists: names as written, comma-separated; or a short description for group or collection shows.
- url: the absolute link to the exhibition's own page when the page gives one, else null.
- mediums: the art forms shown, chosen only from this list: {mediums}. Pick every one that clearly applies (works on paper count as Drawing; moving image, sound and games as Video & digital; whakairo as Carving). Use Mixed media for group or survey shows of many kinds. Leave the list empty when the page does not say.
- note: one short sentence only for practical facts on the page (summer closure, opening hours, offsite location); else null.
- If no exhibitions qualify, return an empty list."""


def extract(client, venue: dict, text: str, today: date) -> list[dict]:
    from pydantic import BaseModel

    class Show(BaseModel):
        title: str
        artists: str
        start: str | None
        end: str | None
        end_label: str | None
        url: str | None
        note: str | None
        mediums: list[str]

    class Listing(BaseModel):
        exhibitions: list[Show]

    prompt = (
        f"Venue: {venue['name']} ({venue['type']}, {venue['address']})\n"
        f"Page: {venue['exhibitions_url']}\n"
        f"Today in Wellington: {today.isoformat()}\n\n{RULES.format(mediums=', '.join(MEDIUMS))}\n\n"
        f"<page>\n{text}\n</page>"
    )
    resp = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
        output_format=Listing,
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("model declined this page")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("answer was cut off")
    shows = []
    for s in resp.parsed_output.exhibitions:
        d = s.model_dump()
        for k in ("start", "end"):
            if not parse_day(d[k]):
                d[k] = None
        if d["url"]:
            d["url"] = urljoin(venue["exhibitions_url"], d["url"])
            if not d["url"].startswith("http"):
                d["url"] = None
        d["url"] = d["url"] or venue["exhibitions_url"]
        d["mediums"] = [m for m in MEDIUMS if m in set(d.get("mediums") or [])]
        d = {k: v for k, v in d.items() if v not in (None, "") or k == "mediums"}
        if d.get("title"):
            shows.append(d)
    return shows


# ---------------------------------------------------------------- images

IMAGE_DAYS = 14
SKIP_IMG = re.compile(r"(logo|icon|favicon|sprite|placeholder|avatar|badge|button|cart|spacer|pixel|\.gif|\.svg)(\b|_|-|\.|$)", re.I)


def find_image(url: str) -> str | None:
    """Return the page's share image (og:image etc.), else its first sizeable picture."""
    import requests
    from bs4 import BeautifulSoup

    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (compatible; wellington-exhibitions-guide/1.0)"})
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    found = []
    for attrs in ({"property": "og:image:secure_url"}, {"property": "og:image"}, {"name": "og:image"},
                  {"name": "twitter:image"}, {"property": "twitter:image"}, {"name": "twitter:image:src"}):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            found.append(tag["content"])
    link = soup.find("link", rel="image_src")
    if link and link.get("href"):
        found.append(link["href"])
    scope = soup.find("main") or soup.find("article") or soup.body or soup
    for img in scope.find_all("img"):
        src = img.get("data-src") or img.get("src") or ""
        if not src and img.get("srcset"):
            src = img["srcset"].split(",")[0].split()[0]
        w = img.get("width") or ""
        if src and not src.startswith("data:") and not (w.isdigit() and int(w) < 200):
            found.append(src)
    for cand in found:
        full = urljoin(r.url, cand.strip())
        path = urlparse(full).path
        if not full.startswith("http") or path in ("", "/") or path.endswith("/") or SKIP_IMG.search(path):
            continue
        return "https://" + full[len("http://"):] if full.startswith("http://") else full
    return None


def fill_images(state: list[dict], today: date) -> int:
    cache: dict[str, str | None] = {}
    added = 0
    for e in state:
        url = e.get("url")
        if not url:
            continue
        checked = parse_day(e.get("image_checked"))
        if e.get("image_for") == url and checked and (today - checked).days < IMAGE_DAYS:
            continue
        if url not in cache:
            try:
                cache[url] = find_image(url)
            except Exception as exc:
                print(f"  image lookup failed for {url}: {exc}")
                cache[url] = e.get("image") if e.get("image_for") == url else None
        img = cache[url]
        if img:
            added += e.get("image") != img
            e["image"] = img
        else:
            e.pop("image", None)
        e["image_for"] = url
        e["image_checked"] = today.isoformat()
    # The same picture on several different show pages of one venue is a site-wide default, not the show's.
    seen: dict[tuple[str, str], set[str]] = {}
    for e in state:
        if e.get("image"):
            seen.setdefault((e["venue"], e["image"]), set()).add(e["url"])
    for e in state:
        if e.get("image") and len(seen[(e["venue"], e["image"])]) > 1:
            e.pop("image")
    return added


# ---------------------------------------------------------------- merging

def merge(state: list[dict], venue_id: str, shows: list[dict], today: date) -> list[dict]:
    old = {norm(e["title"]): e for e in state if e["venue"] == venue_id}
    keep = [e for e in state if e["venue"] != venue_id or e.get("pinned") or e.get("long_term")]
    kept_titles = {norm(e["title"]) for e in keep if e["venue"] == venue_id}
    for s in shows:
        key = norm(s["title"])
        if key in kept_titles:
            continue
        prev = old.get(key, {})
        entry = {
            "id": f"{venue_id}--{slug(s['title'])}",
            "venue": venue_id,
            "artists": "",
            **{k: v for k, v in prev.items() if k in ("note", "start_label", "end_label", "image", "image_for", "image_checked")},
            **s,
            "mediums": s.get("mediums") or prev.get("mediums") or [],
            "source": "auto",
            "last_seen": today.isoformat(),
        }
        keep.append(entry)
    return keep


def prune(state: list[dict], today: date) -> tuple[list[dict], int]:
    out = []
    for e in state:
        if e.get("long_term") and not e.get("end"):
            out.append(e)
            continue
        end = parse_day(e.get("end"))
        if end and end < today:
            continue
        if not end and not e.get("long_term"):
            seen = parse_day(e.get("last_seen")) or today
            if (today - seen).days > STALE_DAYS:
                continue
        out.append(e)
    return out, len(state) - len(out)


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-fetch", action="store_true", help="skip reading venue pages")
    ap.add_argument("--only", nargs="*", help="venue ids to refresh")
    ap.add_argument("--no-images", action="store_true", help="skip looking up preview images")
    args = ap.parse_args()

    now = datetime.now(TZ)
    today = now.date()
    venues = json.loads(VENUES.read_text())
    state = json.loads(STATE.read_text())
    report: dict[str, dict] = {}

    fetch = not args.no_fetch and bool(os.environ.get("ANTHROPIC_API_KEY"))
    if not args.no_fetch and not fetch:
        print("ANTHROPIC_API_KEY not set: skipping venue pages, pruning only.")
    if fetch:
        import anthropic

        client = anthropic.Anthropic()
        for v in venues:
            if not v.get("exhibitions_url") or (args.only and v["id"] not in args.only):
                continue
            print(f"- {v['name']}")
            try:
                shows = extract(client, v, page_text(v["exhibitions_url"]), today)
                print(f"  {len(shows)} shows")
                report[v["id"]] = {"ok": True, "found": len(shows), "checked": now.isoformat(timespec="minutes")}
                if shows:
                    state = merge(state, v["id"], shows, today)
            except Exception as exc:  # one bad site must not stop the run
                print(f"  failed: {exc}")
                report[v["id"]] = {"ok": False, "error": str(exc)[:200], "checked": now.isoformat(timespec="minutes")}

    state, dropped = prune(state, today)
    print(f"Dropped {dropped} closed or stale shows; {len(state)} remain.")
    if not args.no_fetch and not args.no_images:
        print(f"Preview images: {fill_images(state, today)} new or changed.")
    ids = {v["id"] for v in venues}
    state = [e for e in state if e["venue"] in ids]
    state.sort(key=lambda e: (e["venue"], e.get("end") or "9999", e["title"]))

    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    previous = {}
    if OUT.exists():
        try:
            previous = json.loads(OUT.read_text()).get("checks", {})
        except ValueError:
            previous = {}
    OUT.write_text(json.dumps({
        "generated": now.isoformat(timespec="minutes"),
        "today": today.isoformat(),
        "auto": fetch,
        "model": MODEL if fetch else None,
        "checks": {**previous, **report},
        "mediums": MEDIUMS,
        "venues": venues,
        "exhibitions": state,
    }, ensure_ascii=False, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
