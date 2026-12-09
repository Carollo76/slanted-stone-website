#!/usr/bin/env python3
"""Weekly Facebook + Instagram performance snapshot for Slanted Stone Chalet.

Read-only. Uses the same Meta secrets the posting workflows use:
  FB_PAGE_ACCESS_TOKEN, FB_PAGE_ID, IG_ACCOUNT_ID
Writes data/social-insights/<YYYY-MM-DD>.json (UTC run date). Apollo (OpenBot
agent) reads these files every Monday and writes the weekly report.

Meta renames and retires insight metrics often, so every metric is requested on
its own. A metric that fails is recorded under "errors" instead of failing the
run; the run only fails when the token cannot read the Page or IG account at all.
The access token is never printed.
"""
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

GRAPH = "https://graph.facebook.com/v25.0"
TOKEN = os.environ["FB_PAGE_ACCESS_TOKEN"]
PAGE_ID = os.environ["FB_PAGE_ID"]
IG_ID = os.environ.get("IG_ACCOUNT_ID", "")
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "28"))

IG_REEL_METRICS = ["views", "reach", "likes", "comments", "saved", "shares",
                   "total_interactions", "ig_reels_avg_watch_time",
                   "ig_reels_video_view_total_time"]
IG_FEED_METRICS = ["views", "reach", "likes", "comments", "saved", "shares",
                   "total_interactions"]
# post_impressions_unique was retired (returns an empty list, no error). Meta's
# replacements: post_media_view = views, post_total_media_view_unique = unique
# viewers (the closest thing to reach). Checked against v25.0 on 2026-12-09.
FB_POST_METRICS = ["post_media_view", "post_total_media_view_unique", "post_clicks",
                   "post_reactions_by_type_total", "post_video_views",
                   "post_video_avg_time_watched"]
# Reel reach/views come from the Reel's entry in FB_POST_METRICS; the
# post_media_view metrics are not available on the video_insights edge.
FB_REEL_METRICS = ["blue_reels_play_count", "fb_reels_total_plays",
                   "fb_reels_replay_count", "post_video_avg_time_watched",
                   "post_video_view_time", "post_video_likes_by_reaction_type"]

errors = Counter()


def get(path, **params):
    params["access_token"] = TOKEN
    url = f"{GRAPH}/{path}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            return json.load(resp), None
    except urllib.error.HTTPError as exc:
        try:
            msg = json.load(exc).get("error", {}).get("message", str(exc))
        except Exception:
            msg = str(exc)
        return None, f"HTTP {exc.code}: {msg}"[:300]
    except Exception as exc:  # network errors
        return None, str(exc)[:300]


def get_all(path, max_pages=5, **params):
    """Follow paging.next for list edges."""
    items, data, err = [], *get(path, **params)
    pages = 0
    while data and pages < max_pages:
        items.extend(data.get("data", []))
        nxt = data.get("paging", {}).get("next")
        if not nxt:
            break
        try:
            with urllib.request.urlopen(nxt, timeout=30) as resp:
                data = json.load(resp)
        except Exception as exc:
            err = str(exc)[:300]
            break
        pages += 1
    return items, err


def insight(obj_id, name, edge="insights", label=""):
    data, err = get(f"{obj_id}/{edge}", metric=name)
    if err:
        errors[f"{label or edge}:{name}: {err}"] += 1
        return None
    rows = data.get("data", [])
    if not rows:
        # Retired metrics often come back as an empty list instead of an error.
        # Video metrics on non-video FB posts (e.g. link shares) are empty by design.
        if not (label == "fb_post" and name.startswith("post_video")):
            errors[f"{label or edge}:{name}: empty result (metric may be retired)"] += 1
        return None
    row = rows[0]
    if "total_value" in row:
        return row["total_value"].get("value")
    values = row.get("values", [])
    return values[-1].get("value") if values else None


def parse_ts(value):
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return dt.datetime.strptime(value, fmt)
        except (TypeError, ValueError):
            pass
    return None


def main():
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(days=LOOKBACK_DAYS)
    out = {"run_at": now.isoformat(timespec="seconds"),
           "window": {"since": since.isoformat(timespec="seconds"),
                      "until": now.isoformat(timespec="seconds"),
                      "days": LOOKBACK_DAYS},
           "accounts": {}, "instagram": [], "facebook_posts": [],
           "facebook_reels": [], "errors": {}}

    page, err = get(PAGE_ID, fields="name,followers_count,fan_count")
    if err:
        print(f"Cannot read the Facebook Page: {err}", file=sys.stderr)
        return 1
    out["accounts"]["facebook"] = page

    if IG_ID:
        ig, err = get(IG_ID, fields="username,followers_count,media_count")
        if err:
            print(f"Cannot read the Instagram account: {err}", file=sys.stderr)
            return 1
        out["accounts"]["instagram"] = ig

        media, err = get_all(f"{IG_ID}/media", limit=50,
                             fields="id,caption,media_type,media_product_type,"
                                    "timestamp,permalink,like_count,comments_count")
        if err:
            errors[f"ig:media list: {err}"] += 1
        for m in media:
            ts = parse_ts(m.get("timestamp"))
            if not ts or ts < since:
                continue
            is_reel = m.get("media_product_type") == "REELS"
            names = IG_REEL_METRICS if is_reel else IG_FEED_METRICS
            m["insights"] = {n: insight(m["id"], n, label="ig") for n in names}
            out["instagram"].append(m)

    posts, err = get_all(f"{PAGE_ID}/posts", limit=50, since=int(since.timestamp()),
                         fields="id,message,created_time,permalink_url,status_type,"
                                "shares,reactions.summary(total_count).limit(0),"
                                "comments.summary(total_count).limit(0)")
    if err:
        errors[f"fb:posts list: {err}"] += 1
    for p in posts:
        p["reactions_total"] = p.pop("reactions", {}).get("summary", {}).get("total_count")
        p["comments_total"] = p.pop("comments", {}).get("summary", {}).get("total_count")
        p["shares_total"] = p.pop("shares", {}).get("count")
        p["insights"] = {n: insight(p["id"], n, label="fb_post") for n in FB_POST_METRICS}
        out["facebook_posts"].append(p)

    reels, err = get_all(f"{PAGE_ID}/video_reels", limit=50,
                         fields="id,description,created_time,permalink_url,length")
    if err:
        errors[f"fb:reels list: {err}"] += 1
    for r in reels:
        ts = parse_ts(r.get("created_time"))
        if not ts or ts < since:
            continue
        r["insights"] = {n: insight(r["id"], n, edge="video_insights", label="fb_reel")
                         for n in FB_REEL_METRICS}
        out["facebook_reels"].append(r)

    out["errors"] = dict(errors)
    path = os.path.join("data", "social-insights", f"{now.date().isoformat()}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(out, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    print(f"Wrote {path}: {len(out['instagram'])} IG items, "
          f"{len(out['facebook_posts'])} FB posts, {len(out['facebook_reels'])} FB reels, "
          f"{sum(errors.values())} metric errors ({len(errors)} kinds).")
    for msg, count in errors.most_common(8):
        print(f"  {count}x {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
