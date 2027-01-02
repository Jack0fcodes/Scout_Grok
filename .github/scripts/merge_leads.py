#!/usr/bin/env python3
"""
Merge all per-run lead files from inbox/ into the canonical leads.json.

Design goals:
- Grok only ever CREATES files in inbox/ (create-only -> it can never overwrite
  or wipe the canonical feed). This script is the single writer of leads.json.
- Deterministic, idempotent merge: de-duplicate by post_id, sort newest-first.
- Normalizes every record to the exact schema the Scout iOS app decodes, so
  schema drift in Grok's output (legacy keys, bad quality strings, fractional
  seconds, nulls) is auto-corrected instead of breaking the app's strict decoder.

Run from the repo root: python3 .github/scripts/merge_leads.py
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INBOX_GLOB = os.path.join(REPO_ROOT, "inbox", "*.json")

# Grok writes create-only files into a single inbox/. This script routes each lead
# to the right endpoint file BY PLATFORM, so the X/Twitter and Meta feeds stay
# separate without either Grok task needing its own inbox.
X_FEED = "leads.json"          # Twitter/X (and any non-Meta platform)
META_FEED = "leads_meta.json"  # Meta platforms: Facebook, Instagram, Threads

MAX_LEADS = 2000
VALID_QUALITY = {"High Quality", "Medium", "Low"}

# Required keys in the exact order the app expects.
REQUIRED_KEYS = [
    "post_id", "platform", "source", "author", "title",
    "content", "url", "quality", "budget", "created_at",
]


def _first(d: dict, *keys: str) -> str:
    """Return the first present, non-null value among keys, as a string."""
    for k in keys:
        if k in d and d[k] is not None:
            return str(d[k])
    return ""


def _normalize_quality(value: str) -> str:
    v = (value or "").strip().lower()
    if v in {"high quality", "high", "high-quality", "highquality"}:
        return "High Quality"
    if v in {"medium", "med", "mid"}:
        return "Medium"
    if v in {"low"}:
        return "Low"
    # Unknown / empty -> safe default that always decodes.
    return "Medium"


def _normalize_date(value: str) -> str:
    """Return ISO-8601 UTC with no fractional seconds (e.g. 2026-06-09T05:34:12Z)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    candidate = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        # Last resort: strip an obvious fractional-seconds + Z pattern.
        return raw.split(".")[0].rstrip("Z") + "Z" if "." in raw else raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# Instagram/Threads embed the exact publish time in the high bits of every post's
# media ID, and the shortcode in the post URL is a base64 encoding of that ID. So
# for IG/Threads we compute created_at from the URL instead of trusting Grok's
# value, which it tends to estimate (observed 1-16h off). Facebook URLs carry no
# such timestamp, so FB keeps Grok's reported time.
_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_SHORTCODE_INDEX = {c: i for i, c in enumerate(_SHORTCODE_ALPHABET)}
_INSTAGRAM_EPOCH_MS = 1314220021721  # custom epoch shared by Instagram and Threads

# An exactly-11-char shortcode after /p/, /reel(s)/, /tv/ or /post/, cleanly
# delimited so a partial or over-long token is never decoded by mistake.
_SHORTCODE_RE = re.compile(r"/(?:p|reel|reels|tv|post)/([A-Za-z0-9_-]{11})(?:[/?#]|$)", re.I)


def _created_at_from_url(url: str) -> str:
    """Decode the true publish time (ISO-8601 UTC) from an IG/Threads post URL.

    Returns "" when the URL has no cleanly-delimited 11-character shortcode, or
    the decode yields an implausible date, so the caller falls back to Grok's value.
    """
    if not url:
        return ""
    m = _SHORTCODE_RE.search(url)
    if not m:
        return ""
    number = 0
    for ch in m.group(1):
        idx = _SHORTCODE_INDEX.get(ch)
        if idx is None:
            return ""
        number = number * 64 + idx
    ms = (number >> 23) + _INSTAGRAM_EPOCH_MS
    try:
        dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    if dt.year < 2015 or dt.year > 2100:  # sanity guard against a bad decode
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _created_at_for(platform: str, url: str, raw_value: str) -> str:
    """created_at for a lead: decoded from the URL for IG/Threads, else Grok's value."""
    p = (platform or "").lower()
    if "instagram" in p or "threads" in p:
        decoded = _created_at_from_url(url)
        if decoded:
            return decoded
    return _normalize_date(raw_value)


def normalize_lead(raw: dict) -> dict | None:
    """Coerce one record to the exact Scout schema. Returns None if unusable."""
    if not isinstance(raw, dict):
        return None

    post_id = _first(raw, "post_id", "id")
    url = _first(raw, "url", "postLink", "post_link", "link")
    if not post_id:
        # Derive a stable id from the url so we never drop a real lead.
        post_id = "auto-" + str(abs(hash(url)) % (10 ** 16)) if url else ""
    if not post_id and not url and not _first(raw, "title"):
        return None  # genuinely empty record

    platform = _first(raw, "platform")
    return {
        "post_id": post_id,
        "platform": platform,
        "source": _first(raw, "source"),
        "author": _first(raw, "author"),
        "title": _first(raw, "title"),
        "content": _first(raw, "content", "description"),
        "url": url,
        "quality": _normalize_quality(_first(raw, "quality", "priority")),
        "budget": _first(raw, "budget"),
        "created_at": _created_at_for(
            platform, url, _first(raw, "created_at", "datePosted", "date_posted")
        ),
    }


def dedupe_key(lead: dict) -> str:
    """A stable key identifying the same real post across runs.

    Grok formats post_id inconsistently (e.g. "x-123" vs "twitter-123"), so we key
    on the post URL instead. For Twitter/X we extract the numeric status id, which is
    identical regardless of x.com vs twitter.com, www, tracking query params, or handle.
    Falls back to a normalized URL, then to post_id.
    """
    url = (lead.get("url") or "").strip()
    if url:
        # Twitter/X status id (same post regardless of x.com/twitter.com, handle, params).
        m = re.search(r"(?:twitter\.com|x\.com)/[^/]+/status(?:es)?/(\d+)", url, re.I)
        if m:
            return "x:" + m.group(1)
        # Instagram post/reel shortcode (same post via /p/CODE or /<user>/p/CODE).
        m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel|tv)/([A-Za-z0-9_-]+)", url, re.I)
        if m:
            return "ig:" + m.group(1)
        # Threads post id.
        m = re.search(r"threads\.(?:net|com)/@[^/]+/post/([A-Za-z0-9_-]+)", url, re.I)
        if m:
            return "th:" + m.group(1)
        # Facebook numeric post/story id (posts/, permalink/, story_fbid=, fbid=).
        m = re.search(r"facebook\.com/.*?(?:/posts/|/permalink/|story_fbid=|[?&]fbid=)(\d+)", url, re.I)
        if m:
            return "fb:" + m.group(1)
        # Fallback: normalized host + path (no query/fragment/trailing slash).
        parts = urlsplit(url if "://" in url else "https://" + url)
        host = parts.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        return host + parts.path.rstrip("/").lower()
    return "id:" + (lead.get("post_id") or "").strip().lower()


def feed_for(lead: dict) -> str:
    """Route a lead to its endpoint file by platform."""
    p = (lead.get("platform") or "").strip().lower()
    if any(k in p for k in ("facebook", "instagram", "threads", "meta")) or p in {"fb", "ig"}:
        return META_FEED
    return X_FEED


def load_array(path: str) -> list[dict]:
    """Load a JSON file that may be a bare array, a wrapper object, or a single object."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  ! skipping {os.path.relpath(path, REPO_ROOT)}: {exc}", file=sys.stderr)
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("leads"), list):
            return [x for x in data["leads"] if isinstance(x, dict)]
        return [data]
    return []


def _finalize(normalized: list[dict]) -> list[dict]:
    """De-duplicate by canonical post key (newest wins), sort, and cap."""
    normalized.sort(key=lambda r: r["created_at"], reverse=True)
    seen: set[str] = set()
    out: list[dict] = []
    for rec in normalized:
        key = dedupe_key(rec)
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out[:MAX_LEADS]


def main() -> int:
    records: list[dict] = []

    # Existing feed files first (lowest priority on ties). Reading both means Meta
    # leads currently mixed into leads.json get re-routed to leads_meta.json.
    for feed in (X_FEED, META_FEED):
        path = os.path.join(REPO_ROOT, feed)
        if os.path.exists(path):
            records.extend(load_array(path))

    # All inbox files (each run Grok wrote).
    inbox_files = sorted(glob.glob(INBOX_GLOB))
    for path in inbox_files:
        records.extend(load_array(path))

    # Normalize, drop empties, and route each lead to its feed by platform.
    buckets: dict[str, list[dict]] = {X_FEED: [], META_FEED: []}
    for raw in records:
        lead = normalize_lead(raw)
        if lead:
            buckets[feed_for(lead)].append(lead)

    for feed, recs in buckets.items():
        merged = _finalize(recs)
        with open(os.path.join(REPO_ROOT, feed), "w", encoding="utf-8") as fh:
            json.dump(merged, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print(f"{feed}: {len(merged)} unique leads")

    # Clear processed inbox files (the Action commit uses GITHUB_TOKEN, which does
    # not re-trigger the workflow, so there is no risk of a loop).
    for path in inbox_files:
        os.remove(path)

    print(f"Processed {len(inbox_files)} inbox file(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
