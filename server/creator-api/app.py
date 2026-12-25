"""Creator Tools API: YouTube Data API v3, YouTube autocomplete, Gemini text
generation and a thumbnail/banner image proxy for /creator-tools/*.

Keys are read from the environment only (see creator-api.env.example) and are
never sent to the browser.
"""

import asyncio
import json
import os
import random
import re
import signal
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

YT_KEYS = [k.strip() for k in os.environ.get("YOUTUBE_API_KEYS", os.environ.get("YOUTUBE_API_KEY", "")).split(",") if k.strip()]
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = [m.strip() for m in os.environ.get("GEMINI_MODELS", "gemini-3.5-flash,gemini-3.8-flash,gemini-3.7-flash,gemini-2.5-flash,gemini-flash-latest").split(",") if m.strip()]
DATA_DIR = Path(os.environ.get("CREATOR_DATA_DIR", "/var/lib/creator-api"))
YT = "https://www.googleapis.com/youtube/v3"

IMG_HOSTS = ("i.ytimg.com", "i9.ytimg.com", "yt3.ggpht.com", "yt3.googleusercontent.com", "lh3.googleusercontent.com")

app = FastAPI(title="Creator Tools API")
client = httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (compatible; BainslaTools/1.0)"})

# ---------------------------------------------------------------- helpers

_cache: dict[str, tuple[float, object]] = {}


def cache_get(key: str):
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    _cache.pop(key, None)
    return None


def cache_set(key: str, value, ttl: int):
    if len(_cache) > 5000:
        now = time.time()
        for k in [k for k, v in _cache.items() if v[0] < now][:2000]:
            _cache.pop(k, None)
        if len(_cache) > 5000:
            _cache.clear()
    _cache[key] = (time.time() + ttl, value)


_hits: dict[str, deque] = defaultdict(deque)


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "?")
    path = request.url.path
    if path.startswith("/dl/status/") or path.startswith("/studio/job/"):  # cheap polling of a known job id
        return await call_next(request)
    limit = 20 if path.startswith("/ai/") else 6 if (path == "/sign/requests" and request.method == "POST") else 12 if (path.startswith("/auth/") and path != "/auth/logout" and request.method == "POST") else 90
    bucket = _hits[ip + ("auth-post" if limit == 12 else request.url.path[:4])]
    now = time.time()
    while bucket and bucket[0] < now - 60:
        bucket.popleft()
    if len(bucket) >= limit:
        return JSONResponse({"error": "Too many requests, please wait a minute."}, status_code=429)
    bucket.append(now)
    return await call_next(request)


class YTError(Exception):
    pass


_key_blocked_until: dict[str, float] = {}


async def yt(endpoint: str, **params):
    """Try keys in order; a key that ran out of quota is skipped for an hour, so the primary key is used again after the daily reset."""
    if not YT_KEYS:
        raise HTTPException(503, "YouTube data is not configured yet.")
    last = None
    for key in YT_KEYS:
        if _key_blocked_until.get(key, 0) > time.time():
            continue
        r = await client.get(f"{YT}/{endpoint}", params={**params, "key": key})
        if r.status_code == 200:
            return r.json()
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        reason = (err.get("errors") or [{}])[0].get("reason", "")
        last = err.get("message") or r.text[:200]
        if reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
            _key_blocked_until[key] = time.time() + (60 if reason == "rateLimitExceeded" else 3600)
            continue
        if r.status_code == 404 or reason in ("videoNotFound", "playlistNotFound", "channelNotFound"):
            raise HTTPException(404, "Not found on YouTube. Check the link.")
        if reason == "commentsDisabled":
            raise HTTPException(400, "Comments are turned off for this video.")
        raise HTTPException(502, f"YouTube error: {re.sub(r'<[^>]+>', '', last or '')}")
    raise HTTPException(503, "Daily YouTube quota is used up. Please try again tomorrow.")


def video_id_of(raw: str) -> str:
    s = (raw or "").strip()
    if re.fullmatch(r"[\w-]{11}", s):
        return s
    try:
        u = urlparse(s if "://" in s else "https://" + s)
    except ValueError:
        u = None
    if u and u.netloc:
        q = parse_qs(u.query)
        if "v" in q and re.fullmatch(r"[\w-]{11}", q["v"][0]):
            return q["v"][0]
        m = re.search(r"(?:youtu\.be/|/shorts/|/embed/|/live/|/v/)([\w-]{11})", s)
        if m:
            return m.group(1)
    raise HTTPException(400, "Please paste a valid YouTube video link.")


def video_ids_of(raw: str) -> list[str]:
    out = []
    for part in re.split(r"[\s,]+", raw or ""):
        if not part:
            continue
        try:
            vid = video_id_of(part)
        except HTTPException:
            continue
        if vid not in out:
            out.append(vid)
    return out


def playlist_id_of(raw: str) -> str:
    s = (raw or "").strip()
    m = re.search(r"[?&]list=([\w-]+)", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"(PL|UU|OL|FL|RD|LL)[\w-]{10,}", s):
        return s
    raise HTTPException(400, "Please paste a valid YouTube playlist link.")


def thumb(thumbs: dict | None) -> str:
    thumbs = thumbs or {}
    for k in ("maxres", "standard", "high", "medium", "default"):
        if thumbs.get(k, {}).get("url"):
            return thumbs[k]["url"]
    return ""


def iso_duration(d: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return days * 86400 + h * 3600 + mi * 60 + s


def parse_keywords(raw: str) -> list[str]:
    return [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', raw or "") if (a or b).strip()]


_categories: dict[str, str] = {}


async def category_names(region="IN") -> dict[str, str]:
    if not _categories:
        try:
            data = await yt("videoCategories", part="snippet", regionCode=region)
        except HTTPException as e:
            if e.status_code == 503:
                return {}
            raise
        for it in data.get("items", []):
            _categories[it["id"]] = it["snippet"]["title"]
        _categories.setdefault("29", "Nonprofits & Activism")
    return _categories


def map_video(it: dict, cats: dict[str, str]) -> dict:
    sn, st, cd = it.get("snippet", {}), it.get("statistics", {}), it.get("contentDetails", {})
    status = it.get("status", {})
    secs = iso_duration(cd.get("duration", ""))
    return {
        "id": it.get("id"),
        "url": f"https://www.youtube.com/watch?v={it.get('id')}",
        "title": sn.get("title", ""),
        "description": sn.get("description", ""),
        "channelId": sn.get("channelId", ""),
        "channelTitle": sn.get("channelTitle", ""),
        "publishedAt": sn.get("publishedAt", ""),
        "tags": sn.get("tags", []),
        "categoryId": sn.get("categoryId", ""),
        "category": cats.get(sn.get("categoryId", ""), sn.get("categoryId", "")),
        "defaultLanguage": sn.get("defaultLanguage") or sn.get("defaultAudioLanguage") or "",
        "liveBroadcastContent": sn.get("liveBroadcastContent", ""),
        "thumbnails": {k: v.get("url") for k, v in (sn.get("thumbnails") or {}).items()},
        "thumbnail": thumb(sn.get("thumbnails")),
        "duration": secs,
        "definition": cd.get("definition", ""),
        "caption": cd.get("caption") == "true",
        "licensedContent": cd.get("licensedContent", False),
        "dimension": cd.get("dimension", ""),
        "privacyStatus": status.get("privacyStatus", ""),
        "embeddable": status.get("embeddable", True),
        "madeForKids": status.get("madeForKids", False),
        "license": status.get("license", ""),
        "views": int(st.get("viewCount", 0) or 0),
        "likes": int(st.get("likeCount", 0) or 0),
        "comments": int(st.get("commentCount", 0) or 0),
        "topics": [t.rsplit("/", 1)[-1].replace("_", " ") for t in it.get("topicDetails", {}).get("topicCategories", [])],
    }


WATCH_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "CONSENT=YES+1; SOCS=CAI",
}
_watch_sem = asyncio.Semaphore(4)


async def video_from_watch_page(vid: str) -> dict | None:
    """Quota-free fallback: read the public watch page when the API quota is used up."""
    async with _watch_sem:
        try:
            r = await client.get(f"https://www.youtube.com/watch?v={vid}&hl=en", headers=WATCH_HEADERS)
        except httpx.HTTPError:
            return None
    m = re.search(r"ytInitialPlayerResponse\s*=\s*(\{.+?\});(?:var |</script)", r.text)
    if not m:
        return None
    try:
        d = json.loads(m.group(1))
    except ValueError:
        return None
    v = d.get("videoDetails") or {}
    if v.get("videoId") != vid:
        return None
    mf = (d.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    best = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    return {
        "id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "title": v.get("title", ""),
        "description": v.get("shortDescription", ""),
        "channelId": v.get("channelId", ""),
        "channelTitle": v.get("author", ""),
        "publishedAt": mf.get("publishDate", ""),
        "tags": v.get("keywords", []),
        "categoryId": "",
        "category": mf.get("category", ""),
        "defaultLanguage": "",
        "liveBroadcastContent": "live" if v.get("isLive") else "none",
        "thumbnails": {"high": best, "maxres": f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg"},
        "thumbnail": best,
        "duration": int(v.get("lengthSeconds", 0) or 0),
        "definition": "",
        "caption": bool((d.get("captions") or {}).get("playerCaptionsTracklistRenderer")),
        "licensedContent": False,
        "dimension": "",
        "privacyStatus": "unlisted" if mf.get("isUnlisted") else "public",
        "embeddable": (d.get("playabilityStatus") or {}).get("playableInEmbed", True),
        "madeForKids": False,
        "license": "",
        "views": int(v.get("viewCount", 0) or 0),
        "likes": 0,
        "comments": 0,
        "topics": [],
        "partial": True,
    }


async def videos_by_ids(ids: list[str]) -> list[dict]:
    cats = await category_names()
    out: list[dict] = []
    chunks = [ids[i:i + 50] for i in range(0, len(ids), 50)]
    try:
        results = await asyncio.gather(*[
            yt("videos", part="snippet,statistics,contentDetails,status,topicDetails", id=",".join(c), maxResults=50)
            for c in chunks
        ])
    except HTTPException as e:
        if e.status_code != 503:
            raise
        scraped = await asyncio.gather(*[video_from_watch_page(i) for i in ids])
        found = [x for x in scraped if x]
        if not found:
            raise
        return found
    by_id = {}
    for data in results:
        for it in data.get("items", []):
            by_id[it["id"]] = map_video(it, cats)
    for i in ids:
        if i in by_id:
            out.append(by_id[i])
    return out


def map_channel(it: dict) -> dict:
    sn, st, br = it.get("snippet", {}), it.get("statistics", {}), it.get("brandingSettings", {})
    ch = br.get("channel", {})
    banner = br.get("image", {}).get("bannerExternalUrl", "")
    return {
        "id": it.get("id"),
        "url": f"https://www.youtube.com/channel/{it.get('id')}",
        "title": sn.get("title", ""),
        "handle": sn.get("customUrl", ""),
        "description": sn.get("description", ""),
        "publishedAt": sn.get("publishedAt", ""),
        "country": sn.get("country", "") or ch.get("country", ""),
        "thumbnail": thumb(sn.get("thumbnails")),
        "thumbnails": {k: v.get("url") for k, v in (sn.get("thumbnails") or {}).items()},
        "banner": banner,
        "keywords": parse_keywords(ch.get("keywords", "")),
        "keywordsRaw": ch.get("keywords", ""),
        "subscribers": int(st.get("subscriberCount", 0) or 0),
        "hiddenSubscribers": st.get("hiddenSubscriberCount", False),
        "views": int(st.get("viewCount", 0) or 0),
        "videos": int(st.get("videoCount", 0) or 0),
        "uploads": it.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", ""),
        "madeForKids": it.get("status", {}).get("madeForKids", False),
        "topics": [t.rsplit("/", 1)[-1].replace("_", " ") for t in it.get("topicDetails", {}).get("topicCategories", [])],
    }


CH_PARTS = "snippet,statistics,brandingSettings,contentDetails,status,topicDetails"


def approx_count(text: str) -> int:
    m = re.search(r"([\d.,]+)\s*([KMB]?)", text or "")
    if not m:
        return 0
    n = float(m.group(1).replace(",", ""))
    return int(n * {"K": 1e3, "M": 1e6, "B": 1e9}.get(m.group(2), 1))


async def channel_from_page(s: str) -> dict | None:
    """Quota-free fallback: read the public channel page when the API quota is used up."""
    m = re.search(r"(UC[\w-]{22})", s)
    h = re.search(r"youtube\.com/@([^/?&#\s]+)", s) or re.fullmatch(r"@([^/?&#\s]+)", s)
    u = re.search(r"youtube\.com/(?:user|c)/([^/?&#\s]+)", s)
    if m:
        path = "channel/" + m.group(1)
    elif h:
        path = "@" + h.group(1)
    elif u:
        path = ("user/" if "/user/" in s else "c/") + u.group(1)
    else:
        try:
            vid = video_id_of(s) if ("youtu" in s or re.fullmatch(r"[\w-]{11}", s)) else None
        except HTTPException:
            vid = None
        v = await video_from_watch_page(vid) if vid else None
        if not v or not v.get("channelId"):
            return None
        path = "channel/" + v["channelId"]
    try:
        r = await client.get(f"https://www.youtube.com/{quote(path, safe='/@')}?hl=en", headers=WATCH_HEADERS)
    except httpx.HTTPError:
        return None
    mm = re.search(r"var ytInitialData\s*=\s*(\{.+?\});</script", r.text)
    if r.status_code != 200 or not mm:
        return None
    try:
        d = json.loads(mm.group(1))
    except ValueError:
        return None
    md = (d.get("metadata") or {}).get("channelMetadataRenderer") or {}
    cid = md.get("externalId", "")
    if not cid:
        return None
    header = json.dumps(d.get("header") or {})
    subs = re.search(r'"content":\s*"([\d.,]+[KMB]?) subscribers?"', header)
    vids = re.search(r'"content":\s*"([\d.,]+[KMB]?) videos?"', header)
    banner = re.search(r'"imageBannerViewModel":\s*\{"image":\s*\{"sources":\s*\[\{"url":\s*"([^"]+)"', header)
    avatars = (md.get("avatar") or {}).get("thumbnails") or []
    vanity = md.get("vanityChannelUrl", "")
    kw = md.get("keywords", "")
    return {
        "id": cid,
        "url": f"https://www.youtube.com/channel/{cid}",
        "title": md.get("title", ""),
        "handle": vanity.rsplit("/", 1)[-1] if "/@" in vanity else "",
        "description": md.get("description", ""),
        "publishedAt": "",
        "country": "",
        "thumbnail": avatars[-1]["url"] if avatars else "",
        "thumbnails": {"high": avatars[-1]["url"]} if avatars else {},
        "banner": re.sub(r"=w\d+.*$", "", banner.group(1)) if banner else "",
        "keywords": parse_keywords(kw),
        "keywordsRaw": kw,
        "subscribers": approx_count(subs.group(1)) if subs else 0,
        "hiddenSubscribers": not subs,
        "views": 0,
        "videos": approx_count(vids.group(1)) if vids else 0,
        "uploads": "UU" + cid[2:],
        "madeForKids": False,
        "topics": [],
        "partial": True,
    }


async def resolve_channel(raw: str) -> dict:
    s = (raw or "").strip()
    if not s:
        raise HTTPException(400, "Please paste a YouTube channel link or @handle.")
    key = "ch:" + s.lower()
    hit = cache_get(key)
    if hit:
        return hit
    try:
        ch = await resolve_channel_api(s)
    except HTTPException as e:
        if e.status_code != 503:
            raise
        ch = await channel_from_page(s)
        if not ch:
            raise
        cache_set(key, ch, 600)
        return ch
    cache_set(key, ch, 1800)
    return ch


async def resolve_channel_api(s: str) -> dict:
    params = None
    m = re.search(r"(UC[\w-]{22})", s)
    if m:
        params = {"id": m.group(1)}
    else:
        m = re.search(r"youtube\.com/@([^/?&#\s]+)", s) or re.fullmatch(r"@([^/?&#\s]+)", s)
        if m:
            params = {"forHandle": "@" + m.group(1)}
        else:
            m = re.search(r"youtube\.com/user/([^/?&#\s]+)", s)
            if m:
                params = {"forUsername": m.group(1)}
    if params is None:
        try:
            vid = video_id_of(s) if ("youtu" in s or re.fullmatch(r"[\w-]{11}", s)) else None
        except HTTPException:
            vid = None
        if vid:
            v = await yt("videos", part="snippet", id=vid)
            if v.get("items"):
                params = {"id": v["items"][0]["snippet"]["channelId"]}
    data = await yt("channels", part=CH_PARTS, **params) if params else {"items": []}
    if not data.get("items"):
        term = re.sub(r"^https?://(www\.)?youtube\.com/(c/)?", "", s).strip("/@ ")
        if not term:
            raise HTTPException(404, "Channel not found.")
        found = await yt("search", part="snippet", type="channel", maxResults=1, q=term)
        cid = (found.get("items") or [{}])[0].get("id", {}).get("channelId")
        if not cid:
            raise HTTPException(404, "Channel not found. Try the full channel link.")
        data = await yt("channels", part=CH_PARTS, id=cid)
    if not data.get("items"):
        raise HTTPException(404, "Channel not found.")
    return map_channel(data["items"][0])


async def playlist_videos(playlist_id: str, limit: int) -> list[str]:
    ids: list[str] = []
    token = None
    while len(ids) < limit:
        params = {"part": "contentDetails", "playlistId": playlist_id, "maxResults": 50}
        if token:
            params["pageToken"] = token
        data = await yt("playlistItems", **params)
        for it in data.get("items", []):
            vid = it.get("contentDetails", {}).get("videoId")
            if vid:
                ids.append(vid)
        token = data.get("nextPageToken")
        if not token:
            break
    return ids[:limit]


# ---------------------------------------------------------------- YouTube endpoints


@app.get("/health")
async def health():
    return {"status": "ok", "youtube": bool(YT_KEYS), "ai": bool(GEMINI_KEY)}


@app.get("/yt/video")
async def video(url: str):
    vid = video_id_of(url)
    key = "v:" + vid
    hit = cache_get(key)
    if hit:
        return hit
    items = await videos_by_ids([vid])
    if not items:
        raise HTTPException(404, "Video not found or private.")
    cache_set(key, items[0], 600)
    return items[0]


@app.get("/yt/videos")
async def videos(urls: str):
    ids = video_ids_of(urls)[:200]
    if not ids:
        raise HTTPException(400, "Please paste at least one YouTube video link.")
    return {"items": await videos_by_ids(ids)}


@app.get("/yt/channel")
async def channel(url: str):
    return await resolve_channel(url)


@app.get("/yt/channel-videos")
async def channel_videos(url: str, limit: int = 50):
    limit = max(1, min(limit, 2000))
    ch = await resolve_channel(url)
    key = f"cv:{ch['id']}:{limit}"
    hit = cache_get(key)
    if hit:
        return hit
    ids: list[str] = []
    if ch["uploads"] and ch["videos"] > 0:
        try:
            ids = await playlist_videos(ch["uploads"], limit)
        except HTTPException as e:
            if e.status_code != 404:
                raise
    items = await videos_by_ids(ids) if ids else []
    for v in items:
        v.pop("description", None) if limit > 200 else None
    res = {"channel": ch, "items": items}
    cache_set(key, res, 900)
    return res


@app.get("/yt/playlist")
async def playlist(url: str, limit: int = 500):
    pid = playlist_id_of(url)
    limit = max(1, min(limit, 2000))
    key = f"pl:{pid}:{limit}"
    hit = cache_get(key)
    if hit:
        return hit
    meta = await yt("playlists", part="snippet,contentDetails", id=pid)
    if not meta.get("items"):
        raise HTTPException(404, "Playlist not found or private.")
    m = meta["items"][0]
    ids = await playlist_videos(pid, limit)
    items = await videos_by_ids(ids)
    res = {
        "playlist": {
            "id": pid,
            "title": m["snippet"].get("title", ""),
            "channelTitle": m["snippet"].get("channelTitle", ""),
            "description": m["snippet"].get("description", ""),
            "thumbnail": thumb(m["snippet"].get("thumbnails")),
            "itemCount": m.get("contentDetails", {}).get("itemCount", len(ids)),
        },
        "items": items,
        "unavailable": len(ids) - len(items),
    }
    cache_set(key, res, 900)
    return res


def map_comment(c: dict, parent: str | None = None) -> dict:
    sn = c.get("snippet", {})
    return {
        "id": c.get("id"),
        "parentId": parent,
        "author": sn.get("authorDisplayName", ""),
        "authorChannelId": (sn.get("authorChannelId") or {}).get("value", ""),
        "authorImage": sn.get("authorProfileImageUrl", ""),
        "text": sn.get("textOriginal", sn.get("textDisplay", "")),
        "likes": sn.get("likeCount", 0),
        "publishedAt": sn.get("publishedAt", ""),
        "updatedAt": sn.get("updatedAt", ""),
    }


@app.get("/yt/comments")
async def comments(url: str, limit: int = 1000, replies: bool = True, order: str = "time"):
    vid = video_id_of(url)
    limit = max(1, min(limit, 10000))
    order = order if order in ("time", "relevance") else "time"
    key = f"cm:{vid}:{limit}:{replies}:{order}"
    hit = cache_get(key)
    if hit:
        return hit
    out: list[dict] = []
    token = None
    need_more_replies: list[tuple[str, int]] = []
    threads = 0
    partial = False
    deadline = time.time() + 75
    while threads < limit:
        params = {"part": "snippet,replies" if replies else "snippet", "videoId": vid, "maxResults": 100, "order": order, "textFormat": "plainText"}
        if token:
            params["pageToken"] = token
        try:
            data = await yt("commentThreads", **params)
        except HTTPException:
            if not out:
                raise
            partial = True
            break
        for t in data.get("items", []):
            threads += 1
            top = t["snippet"]["topLevelComment"]
            row = map_comment(top)
            row["replyCount"] = t["snippet"].get("totalReplyCount", 0)
            out.append(row)
            got = t.get("replies", {}).get("comments", [])
            if replies:
                out.extend(map_comment(r, top["id"]) for r in reversed(got))
                if row["replyCount"] > len(got):
                    need_more_replies.append((top["id"], len(got)))
        token = data.get("nextPageToken")
        if not token:
            break
        if time.time() > deadline:
            partial = True
            break

    async def fetch_replies(parent: str, have: int):
        rows: list[dict] = []
        rtoken = None
        complete = False
        for _ in range(5):
            params = {"part": "snippet", "parentId": parent, "maxResults": 100, "textFormat": "plainText"}
            if rtoken:
                params["pageToken"] = rtoken
            try:
                data = await yt("comments", **params)
            except HTTPException:
                break
            rows.extend(map_comment(r, parent) for r in data.get("items", []))
            rtoken = data.get("nextPageToken")
            if not rtoken:
                complete = True
                break
        return parent, have, rows, complete

    extra = need_more_replies[:150]
    if len(need_more_replies) > len(extra):
        partial = True
    for i in range(0, len(extra), 10):
        if time.time() > deadline + 20:
            partial = True
            break
        for parent, have, rows, complete in await asyncio.gather(*[fetch_replies(p, h) for p, h in extra[i:i + 10]]):
            if not complete:
                partial = True
            if rows:
                out[:] = [c for c in out if c["parentId"] != parent]
                idx = next((k for k, c in enumerate(out) if c["id"] == parent), len(out) - 1)
                out[idx + 1:idx + 1] = rows
    try:
        v = await videos_by_ids([vid])
    except HTTPException:
        v = []
        partial = True
    res = {"video": v[0] if v else {"id": vid}, "items": out, "threads": threads, "partial": partial}
    cache_set(key, res, 300)
    return res


@app.get("/yt/search-channels")
async def search_channels(q: str, limit: int = 25):
    q = q.strip()
    if not q:
        raise HTTPException(400, "Type something to search.")
    limit = max(1, min(limit, 50))
    key = f"sc:{q.lower()}:{limit}"
    hit = cache_get(key)
    if hit:
        return hit
    found = await yt("search", part="snippet", type="channel", maxResults=limit, q=q)
    ids = [it["id"]["channelId"] for it in found.get("items", []) if it.get("id", {}).get("channelId")]
    items = []
    if ids:
        data = await yt("channels", part="snippet,statistics,brandingSettings,contentDetails", id=",".join(ids))
        by = {it["id"]: map_channel(it) for it in data.get("items", [])}
        items = [by[i] for i in ids if i in by]
    res = {"items": items}
    cache_set(key, res, 6 * 3600)
    return res


@app.get("/yt/search-videos")
async def search_videos(q: str, limit: int = 20, order: str = "relevance"):
    q = q.strip()
    if not q:
        raise HTTPException(400, "Type something to search.")
    order = order if order in ("relevance", "viewCount", "date", "rating") else "relevance"
    key = f"sv:{q.lower()}:{limit}:{order}"
    hit = cache_get(key)
    if hit:
        return hit
    found = await yt("search", part="snippet", type="video", maxResults=max(1, min(limit, 50)), q=q, order=order)
    ids = [it["id"]["videoId"] for it in found.get("items", []) if it.get("id", {}).get("videoId")]
    res = {"items": await videos_by_ids(ids)}
    cache_set(key, res, 6 * 3600)
    return res


TOP_HANDLES = Path(__file__).with_name("top_channels.txt")


@app.get("/yt/top100")
async def top100():
    hit = cache_get("top100")
    if hit:
        return hit
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    store = DATA_DIR / "top100.json"
    saved = json.loads(store.read_text()) if store.exists() else {}
    ids_file = DATA_DIR / "top100-ids.json"
    ids: dict[str, str] = json.loads(ids_file.read_text()) if ids_file.exists() else {}
    handles = [h.strip() for h in TOP_HANDLES.read_text().splitlines() if h.strip() and not h.startswith("#")]
    missing = [h for h in handles if h not in ids]

    async def lookup(h: str):
        try:
            d = await yt("channels", part="id", forHandle=h)
            if d.get("items"):
                ids[h] = d["items"][0]["id"]
        except HTTPException:
            pass

    for i in range(0, len(missing), 10):
        await asyncio.gather(*[lookup(h) for h in missing[i:i + 10]])
    ids_file.write_text(json.dumps(ids))
    uniq = list(dict.fromkeys(ids.values()))
    chans = []
    for i in range(0, len(uniq), 50):
        d = await yt("channels", part="snippet,statistics,brandingSettings,contentDetails", id=",".join(uniq[i:i + 50]))
        chans.extend(map_channel(it) for it in d.get("items", []))
    chans.sort(key=lambda c: c["subscribers"], reverse=True)
    chans = chans[:100]
    today = time.strftime("%Y-%m-%d")
    snaps = saved.get("snapshots", {})
    prev_day = max((d for d in snaps if d < today), default=None)
    prev = snaps.get(prev_day, {}) if prev_day else {}
    for rank, c in enumerate(chans, 1):
        c.pop("description", None)
        c.pop("keywords", None)
        c.pop("keywordsRaw", None)
        c["rank"] = rank
        p = prev.get(c["id"])
        c["prev"] = p
    snaps[today] = {c["id"]: {"rank": c["rank"], "subscribers": c["subscribers"], "views": c["views"], "videos": c["videos"]} for c in chans}
    for d in sorted(snaps)[:-45]:
        snaps.pop(d)
    store.write_text(json.dumps({"snapshots": snaps}))
    res = {"updated": int(time.time()), "comparedTo": prev_day, "items": chans}
    cache_set("top100", res, 6 * 3600)
    return res


@app.get("/yt/categories")
async def categories():
    return await category_names()


# ---------------------------------------------------------------- autocomplete


async def suggest(q: str, hl="en", gl="IN") -> list[str]:
    key = f"sg:{hl}:{gl}:{q.lower()}"
    hit = cache_get(key)
    if hit is not None:
        return hit
    try:
        r = await client.get(
            "https://suggestqueries.google.com/complete/search",
            params={"client": "firefox", "ds": "yt", "hl": hl, "gl": gl, "q": q},
        )
        res = r.json()[1] if r.status_code == 200 else []
    except Exception:
        res = []
    cache_set(key, res, 6 * 3600)
    return res


@app.get("/yt/suggest")
async def suggest_ep(q: str, hl: str = "en", gl: str = "IN"):
    return {"items": await suggest(q.strip(), hl, gl)}


QUESTION_WORDS = ["how", "what", "why", "when", "where", "which", "who", "can", "is", "best"]


@app.get("/yt/keywords")
async def keywords(q: str, hl: str = "en", gl: str = "IN", depth: str = "full"):
    seed = q.strip()
    if not seed:
        raise HTTPException(400, "Type a keyword.")
    probes = [seed] + [f"{seed} {c}" for c in "abcdefghijklmnopqrstuvwxyz0123456789"[: 36 if depth == "full" else 10]]
    questions = [f"{w} {seed}" for w in QUESTION_WORDS]
    prepos = [f"{seed} {p}" for p in ("for", "with", "without", "vs", "near", "in", "to", "and")]
    groups = {"suggestions": probes, "questions": questions, "prepositions": prepos}
    out = {}
    seen = set()
    for name, ps in groups.items():
        results = await asyncio.gather(*[suggest(p, hl, gl) for p in ps])
        items = []
        for lst in results:
            for s in lst:
                k = s.lower().strip()
                if k and k not in seen:
                    seen.add(k)
                    items.append(s)
        out[name] = items
    return out


# ---------------------------------------------------------------- AI


AI_TASKS = {
    "video_ideas": ("Generate {n} fresh, specific YouTube video ideas for a channel about: {input}. {extra} "
                    "Each idea: a catchy working title and one-sentence angle. Mix evergreen and trending formats (shorts, lists, how-to, challenges, reactions)."
                    ' Return JSON: {{"items":[{{"title":"...","angle":"..."}}]}}'),
    "tags": ("Generate {n} YouTube tags for a video about: {input}. {extra} Start with the most specific exact-match phrases, then broader ones, "
             "include common misspellings or Hinglish variants only if natural. No hashtags, no numbering, each tag under 30 characters."
             ' Return JSON: {{"items":["tag1","tag2"]}}'),
    "hashtags": ("Generate {n} relevant hashtags for a YouTube video/short about: {input}. {extra} Mix broad and niche, no spaces inside a hashtag."
                 ' Return JSON: {{"items":["#tag1","#tag2"]}}'),
    "titles": ("Write {n} high click-through YouTube video titles about: {input}. {extra} Each under 70 characters, put the main keyword near the start, "
               "vary styles (how-to, list, curiosity, emotional, question). No clickbait lies. "
               ' Return JSON: {{"items":["title 1","title 2"]}}'),
    "description": ("Write an SEO-friendly YouTube video description for: {input}. {extra} Include a 2-line hook, a short summary, 3-5 chapter timestamps placeholders, "
                    "a call to subscribe and 3 hashtags at the end. Return JSON: {{\"items\":[\"full description\"]}}"),
    "channel_names": ("Suggest {n} unique, brandable YouTube channel names for: {input}. {extra} Short (1-3 words), easy to spell, memorable, mixed styles."
                      ' Return JSON: {{"items":[{{"name":"...","why":"short reason"}}]}}'),
    "podcast_titles": ("Write {n} compelling podcast episode titles for an episode about: {input}. {extra} Under 70 characters, specific, curiosity driven, "
                       'varied formats (guest name, number, question, bold claim). Return JSON: {{"items":["title 1"]}}'),
    "podcast_title_check": ("Evaluate this podcast episode title: \"{input}\". {extra} Score it 0-100 for clarity, curiosity, SEO/searchability, and length. "
                            "Give 3 short strengths/weaknesses and {n} improved alternative titles. "
                            ' Return JSON: {{"score":0,"clarity":0,"curiosity":0,"seo":0,"length":0,"notes":["..."],"items":["better title"]}}'),
}


@app.post("/ai/generate")
async def ai_generate(request: Request):
    if not GEMINI_KEY:
        raise HTTPException(503, "AI is not configured yet.")
    body = await request.json()
    task = body.get("task")
    text = str(body.get("input", "")).strip()[:500]
    if task not in AI_TASKS or not text:
        raise HTTPException(400, "Please type a topic first.")
    n = max(1, min(int(body.get("n", 15) or 15), 40))
    lang = str(body.get("language", "")).strip()[:40]
    tone = str(body.get("tone", "")).strip()[:40]
    extra = " ".join(x for x in [f"The current year is {time.strftime('%Y')}.", f"Write in {lang}." if lang else "", f"Tone: {tone}." if tone else "", str(body.get("extra", ""))[:300]] if x)
    prompt = AI_TASKS[task].format(n=n, input=text, extra=extra)
    key = "ai:" + prompt
    hit = cache_get(key)
    if hit:
        return hit
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.9},
    }
    last = "AI is busy, please try again."
    for model in GEMINI_MODELS:
        try:
            r = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": GEMINI_KEY}, json=payload, timeout=45,
            )
        except httpx.HTTPError:
            continue
        if r.status_code != 200:
            last = f"AI error ({r.status_code}), please try again."
            continue
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            raw = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            raw = re.sub(r"^```(?:json)?|```$", "", raw.strip()).strip()
            data = json.loads(raw)
        except (KeyError, IndexError, ValueError):
            continue
        if isinstance(data, list):
            data = {"items": data}
        cache_set(key, data, 3600)
        return data
    raise HTTPException(502, last)


# ---------------------------------------------------------------- image proxy


def _is_allowed_img_host(url: str) -> bool:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or p.port not in (None, 80, 443):
        return False
    host = (p.hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in IMG_HOSTS) or host.endswith(".ggpht.com")


@app.get("/img")
async def img(url: str, name: str = ""):
    if not _is_allowed_img_host(url):
        raise HTTPException(400, "Only YouTube images are allowed.")
    status, ctype, body, final_url, truncated = await _safe_fetch(
        url, "Mozilla/5.0 (compatible; BainslaTools/1.0)", 15 * 1024 * 1024, accept="image/*,*/*;q=0.8"
    )
    if not _is_allowed_img_host(final_url):
        raise HTTPException(400, "Only YouTube images are allowed.")
    if status != 200:
        raise HTTPException(404, "Image not available in this size.")
    if truncated:
        raise HTTPException(413, "Image too large.")
    ctype = (ctype or "image/jpeg").split(";", 1)[0].strip().lower()
    if not ctype.startswith("image/"):
        raise HTTPException(400, "Not an image.")
    headers = {"Cache-Control": "public, max-age=86400"}
    if name:
        safe = re.sub(r"[^\w.-]+", "_", name)[:100]
        headers["Content-Disposition"] = f'attachment; filename="{safe}"'
    return Response(body, media_type=ctype, headers=headers)


# ---------------------------------------------------------------- any-link artwork (Spotify, Apple Music, JioSaavn, SoundCloud, ...)

import html as _html
import ipaddress
import socket
from urllib.parse import urljoin

THUMB_UAS = (
    "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
)
THUMB_SKIP = re.compile(r"(logo|favicon|apple-touch-icon|/icon[-_.]|/_next/static/|placeholder|default[-_]?(image|share|og))", re.I)
META_RE = re.compile(r"<(meta|link)\b[^>]*>", re.I)
ATTR_RE = re.compile(r"([\w:-]+)\s*=\s*(\"[^\"]*\"|'[^']*')")


RASTER_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif", "image/avif")
_thumb_ok: dict[str, float] = {}


def _approve(url: str):
    now = time.time()
    if len(_thumb_ok) > 20000:
        for k in [k for k, exp in _thumb_ok.items() if exp < now] or list(_thumb_ok)[:5000]:
            _thumb_ok.pop(k, None)
    _thumb_ok[url] = now + 6 * 3600


def _approved(url: str) -> bool:
    return _thumb_ok.get(url, 0) > time.time()


async def _public_ips(url: str) -> list:
    """Resolve the URL's host once; return its addresses (IPv4 first) only if every one is public."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.port not in (None, 80, 443):
        return []
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80), type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos))
    except (OSError, ValueError, UnicodeError):
        return []
    if not ips or not all(ip.is_global for ip in ips):
        return []
    return sorted(ips, key=lambda ip: ip.version)[:4]


# No keep-alive: connections are pinned to an IP, so a pooled one could carry another host's SNI.
_thumb_client = httpx.AsyncClient(timeout=12, limits=httpx.Limits(max_keepalive_connections=0))


async def _safe_fetch(url: str, ua: str, limit: int, accept: str = "*/*"):
    """GET a public URL. Every redirect hop is resolved once, checked, and the connection pinned to that IP
    (Host header + TLS SNI keep the real hostname), so DNS rebinding can't reach internal addresses.
    Returns (status, content-type, body, final_url, truncated)."""
    for _ in range(6):
        ips = await _public_ips(url)
        if not ips:
            raise HTTPException(400, "This link can't be opened.")
        p = urlparse(url)
        try:
            host = p.hostname.encode("idna").decode("ascii")
        except UnicodeError:
            raise HTTPException(400, "This link can't be opened.")
        port = f":{p.port}" if p.port else ""
        last_err = None
        for ip in ips:
            pinned = p._replace(netloc=(f"[{ip}]" if ip.version == 6 else str(ip)) + port).geturl()
            try:
                async with _thumb_client.stream("GET", pinned, follow_redirects=False, extensions={"sni_hostname": host},
                                                headers={"Host": host + port, "User-Agent": ua, "Accept": accept, "Accept-Language": "en-US,en;q=0.8"}) as r:
                    if r.is_redirect and r.headers.get("location"):
                        url = urljoin(url, r.headers["location"])
                        break
                    body, truncated = bytearray(), False
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > limit:
                            truncated = True
                            break
                    return r.status_code, r.headers.get("content-type", ""), bytes(body[:limit]), url, truncated
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                last_err = e
        else:
            raise last_err or HTTPException(400, "This link can't be opened.")
    raise HTTPException(400, "Too many redirects.")


def _page_meta(page: str, base: str):
    imgs, title, oembed = [], "", ""
    for m in META_RE.finditer(page[:600_000]):
        a = {k.lower(): _html.unescape(_html.unescape(v[1:-1])).strip() for k, v in ATTR_RE.findall(m.group(0))}
        key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
        if m.group(1).lower() == "meta":
            val = a.get("content", "")
            if key in ("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src", "image", "thumbnailurl") and val:
                imgs.append(urljoin(base, val))
            elif key in ("og:title", "twitter:title") and val and not title:
                title = val
        else:
            rel, typ = a.get("rel", "").lower(), a.get("type", "").lower()
            if rel == "image_src" and a.get("href"):
                imgs.append(urljoin(base, a["href"]))
            elif "oembed" in typ and "json" in typ and a.get("href"):
                oembed = urljoin(base, a["href"])
    if not title:
        t = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
        title = _html.unescape(t.group(1)).strip() if t else ""
    return imgs, re.sub(r"\s+", " ", title)[:200], oembed


def _variants(u: str):
    """Bigger / alternative sizes of an artwork URL for known CDNs, best first."""
    h = urlparse(u).hostname or ""
    out = []
    if h == "i.scdn.co":
        m = re.match(r"(https://i\.scdn\.co/image/)(ab67616d|ab676161|ab6765630000|ab67706c)(\w+)", u)
        sizes = {"ab67616d": [("000082c1", "Original"), ("0000b273", "Large · 640×640"), ("00001e02", "Medium · 300×300"), ("00004851", "Small · 64×64")],
                 "ab676161": [("0000e5eb", "Large · 640×640"), ("00005174", "Medium · 320×320"), ("0000f178", "Small · 160×160")]}
        if m and m.group(2) in sizes:
            key = m.group(3)[8:]
            out = [(f"{m.group(1)}{m.group(2)}{s}{key}", l) for s, l in sizes[m.group(2)]]
    elif h.endswith("mzstatic.com"):
        b = re.sub(r"/[^/]+$", "", u)
        out = [(f"{b}/3000x3000bb.jpg", "Original · 3000×3000"), (f"{b}/1400x1400bb.jpg", "Large · 1400×1400"), (f"{b}/600x600bb.jpg", "Medium · 600×600")]
    elif h.endswith("sndcdn.com"):
        out = [(re.sub(r"-(t\d+x\d+|large|crop|original)\.", f"-{s}.", u), l) for s, l in (("original", "Original"), ("t500x500", "Large · 500×500"), ("t300x300", "Medium · 300×300"))]
    elif h.endswith("saavncdn.com"):
        out = [(re.sub(r"-\d+x\d+\.(jpg|png|webp)", f"-{s}.\\1", u), l) for s, l in (("500x500", "Large · 500×500"), ("150x150", "Medium · 150×150"))]
    elif h.endswith("dzcdn.net"):
        out = [(re.sub(r"/\d+x\d+[^/]*$", f"/{s}x{s}-000000-80-0-0.jpg", u), f"{s}×{s}") for s in ("1900", "1000", "500")]
    elif h.endswith("gaanacdn.com"):
        out = [(re.sub(r"size_[a-z]+", f"size_{s}", u), l) for s, l in (("xl", "Extra large"), ("l", "Large"), ("m", "Medium"))]
    elif h.endswith(("googleusercontent.com", "ggpht.com")) and "=" in u:
        out = [(re.sub(r"=[^=/]*$", "=s0", u), "Original"), (re.sub(r"=[^=/]*$", "=s900-c-k-c0x00ffffff-no-rj", u), "900×900")]
    return out + [(u, "Original")]


async def _image_ok(u: str) -> bool:
    try:
        code, ctype, body, _, _ = await _safe_fetch(u, THUMB_UAS[1], 2048, "image/*")
    except (HTTPException, httpx.HTTPError):
        return False
    return code == 200 and ctype.split(";")[0].strip().lower() in RASTER_TYPES and len(body) > 200


def _platform(host: str) -> str:
    for k, v in (("spotify", "Spotify"), ("apple.com", "Apple Music"), ("jiosaavn", "JioSaavn"), ("saavn", "JioSaavn"), ("gaana", "Gaana"),
                 ("soundcloud", "SoundCloud"), ("deezer", "Deezer"), ("instagram", "Instagram"), ("youtube", "YouTube"), ("youtu.be", "YouTube"),
                 ("vimeo", "Vimeo"), ("wynk", "Wynk"), ("amazon", "Amazon Music"), ("tidal", "Tidal"), ("facebook", "Facebook"), ("twitter", "X"), ("x.com", "X")):
        if k in host:
            return v
    return host.removeprefix("www.")


async def _loadable(cands) -> list:
    seen, uniq = set(), []
    for c in cands:
        if c[0] not in seen:
            seen.add(c[0])
            uniq.append(c)
    uniq = uniq[:10]
    ok = await asyncio.gather(*[_image_ok(u) for u, _ in uniq])
    images, labels = [], set()
    for (u, label), good in zip(uniq, ok):
        if good and label not in labels:
            labels.add(label)
            images.append({"url": u, "label": label})
    return images


def _expand(imgs) -> list:
    return [v for i in imgs[:3] for v in _variants(i)]


@app.get("/thumb/any")
async def thumb_any(url: str):
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower()
    cached = cache_get("thumb:" + url)
    if cached:
        for im in cached["images"]:
            _approve(im["url"])
        return cached
    title, images, found = "", [], False
    vid = None
    if "youtu" in host:
        try:
            vid = video_id_of(url)
        except HTTPException:
            vid = None
    if vid:
        try:
            r = await client.get("https://www.youtube.com/oembed", params={"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"}, timeout=5)
            title = r.json().get("title", "") if r.status_code == 200 else ""
        except (httpx.HTTPError, ValueError):
            pass
        found = True
        images = await _loadable([(f"https://i.ytimg.com/vi/{vid}/{k}.jpg", l) for k, l in (("maxresdefault", "Max resolution · 1280×720"), ("sddefault", "Standard · 640×480"), ("hqdefault", "High · 480×360"), ("mqdefault", "Medium · 320×180"))])
    else:
        oembed = ""
        for ua in THUMB_UAS:
            try:
                code, ctype, body, final, _ = await _safe_fetch(url, ua, 1_500_000, "text/html,*/*")
            except httpx.HTTPError:
                continue
            if code != 200:
                continue
            if ctype.startswith("image/"):
                imgs = [final]
            else:
                i, t, o = _page_meta(body.decode("utf-8", "ignore"), final)
                title, oembed = title or t, oembed or o
                imgs = [x for x in i if not THUMB_SKIP.search(x)]
            if imgs:
                found = True
                images = await _loadable(_expand(imgs))
                if images:
                    break
        if not images and oembed:
            try:
                code, _, body, _, _ = await _safe_fetch(oembed, THUMB_UAS[1], 300_000, "application/json")
                d = json.loads(body) if code == 200 else {}
                title = title or d.get("title", "")
                if d.get("thumbnail_url"):
                    found = True
                    images = await _loadable(_expand([d["thumbnail_url"]]))
            except (httpx.HTTPError, ValueError, AttributeError):
                pass
    if not images:
        if not found:
            raise HTTPException(404, "No thumbnail found on this link. It may be private, need a login, or not have cover art.")
        raise HTTPException(404, "The thumbnail on this link couldn't be loaded. Please try another link.")
    for im in images:
        _approve(im["url"])
    data = {"platform": _platform(host), "title": title, "images": images}
    count_event("thumbnails")
    cache_set("thumb:" + url, data, 3600)
    return data


@app.get("/thumb/img")
async def thumb_img(url: str, name: str = ""):
    if not _approved(url):
        raise HTTPException(400, "Please get the thumbnail again.")
    limit = 30_000_000
    try:
        code, ctype, body, _, truncated = await _safe_fetch(url, THUMB_UAS[1], limit, "image/*")
    except httpx.HTTPError:
        raise HTTPException(502, "Image could not be loaded. Please try again.")
    ctype = ctype.split(";")[0].strip().lower()
    if truncated:
        raise HTTPException(413, "This image is larger than 30 MB.")
    if code != 200 or ctype not in RASTER_TYPES:
        raise HTTPException(404, "Image not available.")
    headers = {"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"}
    if name:
        ext = {"image/png": "png", "image/webp": "webp", "image/gif": "gif", "image/avif": "avif"}.get(ctype, "jpg")
        safe = re.sub(r"[^\w.-]+", "_", re.sub(r"\.\w{3,4}$", "", name))[:90]
        headers["Content-Disposition"] = f'attachment; filename="{safe}.{ext}"'
    return Response(body, media_type=ctype, headers=headers)


# ---------------------------------------------------------------- signature requests
# Documents are kept on disk (never auto-deleted) under DATA_DIR/sign/<id>/.

import base64
import html as html_lib
import secrets

from fastapi import File, Form, UploadFile

BREVO_KEY = os.environ.get("BREVO_API_KEY", "").strip()
BREVO_FROM = os.environ.get("BREVO_FROM", "").strip()
SITE_URL = os.environ.get("SITE_URL", "https://tools.bainslamusic.com").rstrip("/")
SIGN_DIR = DATA_DIR / "sign"
MAX_PDF = 20 * 1024 * 1024
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


_sign_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def sign_path(rid: str) -> Path:
    if not re.fullmatch(r"[\w-]{16,40}", rid or ""):
        raise HTTPException(404, "Signing request not found.")
    p = SIGN_DIR / rid
    if not (p / "meta.json").exists():
        raise HTTPException(404, "Signing request not found or link is wrong.")
    return p


def load_meta(p: Path) -> dict:
    return json.loads((p / "meta.json").read_text())


def save_meta(p: Path, meta: dict):
    tmp = p / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, indent=1))
    tmp.replace(p / "meta.json")


async def send_mail(to: list[dict], subject: str, body: str, reply_to: dict | None = None, attachments: list[dict] | None = None, sender_name: str = "Bainsla Tools e-Sign"):
    if not BREVO_KEY or not BREVO_FROM:
        raise HTTPException(503, "Email is not configured on the server.")
    payload = {"sender": {"name": sender_name, "email": BREVO_FROM}, "to": to, "subject": subject, "htmlContent": body}
    if reply_to:
        payload["replyTo"] = reply_to
    if attachments:
        payload["attachment"] = attachments
    try:
        r = await client.post("https://api.brevo.com/v3/smtp/email", headers={"api-key": BREVO_KEY, "accept": "application/json"}, json=payload, timeout=60)
    except httpx.HTTPError:
        raise HTTPException(502, "Could not send the email right now. Please try again.")
    if r.status_code >= 300:
        raise HTTPException(502, "Could not send the email right now. Please try again.")
    return r.json().get("messageId", "")


def mail_html(title: str, lines: list[str], button: tuple[str, str] | None = None, footer: str = "Sent via tools.bainslamusic.com e-Sign") -> str:
    btn = (f'<p style="text-align:center;margin:28px 0"><a href="{button[1]}" style="background:#dc2626;color:#fff;padding:14px 30px;'
           f'border-radius:8px;text-decoration:none;font-weight:bold;font-size:16px">{button[0]}</a></p>') if button else ""
    body = "".join(f'<p style="color:#374151;font-size:15px;line-height:1.6">{l}</p>' for l in lines)
    return (f'<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;padding:24px">'
            f'<h2 style="color:#111827">{title}</h2>{body}{btn}'
            f'<hr style="border:none;border-top:1px solid #e5e7eb;margin:28px 0"/>'
            f'<p style="color:#9ca3af;font-size:12px;text-align:center">{footer}</p></div>')


def clean(s: str, n=120) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()[:n]


@app.post("/sign/requests")
async def create_sign_request(
    request: Request,
    pdf: UploadFile = File(...),
    senderName: str = Form(...),
    senderEmail: str = Form(...),
    recipientName: str = Form(...),
    recipientEmail: str = Form(...),
    docTitle: str = Form(""),
    message: str = Form(""),
    areas: str = Form("[]"),
):
    senderName, recipientName, docTitle = clean(senderName), clean(recipientName), clean(docTitle) or "Document"
    senderEmail, recipientEmail = clean(senderEmail).lower(), clean(recipientEmail).lower()
    if not senderName or not recipientName or not EMAIL_RE.match(senderEmail) or not EMAIL_RE.match(recipientEmail):
        raise HTTPException(400, "Please enter valid names and email addresses.")
    data = await pdf.read(MAX_PDF + 1)
    if len(data) > MAX_PDF:
        raise HTTPException(413, "PDF is too large (max 20 MB).")
    if not data.startswith(b"%PDF"):
        raise HTTPException(400, "Please upload a PDF file.")
    try:
        parsed = json.loads(areas)
        if len(parsed) > 50:
            raise HTTPException(400, "You can mark at most 50 signature areas.")
        area_list = [
            {k: float(a[k]) for k in ("x", "y", "width", "height")} | {"page": int(a["page"])}
            for a in parsed
        ]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Invalid signature areas.")
    if not area_list:
        raise HTTPException(400, "Mark at least one signature area.")
    rid = secrets.token_urlsafe(18)
    p = SIGN_DIR / rid
    p.mkdir(parents=True, exist_ok=False)
    (p / "original.pdf").write_bytes(data)
    meta = {
        "id": rid, "status": "awaiting_sender", "createdAt": int(time.time()), "confirmToken": secrets.token_urlsafe(18),
        "senderName": senderName, "senderEmail": senderEmail,
        "recipientName": recipientName, "recipientEmail": recipientEmail,
        "docTitle": docTitle, "message": clean(message, 1000), "areas": area_list,
        "senderIp": request.headers.get("x-real-ip", ""),
    }
    save_meta(p, meta)
    e = html_lib.escape
    confirm = f"{SITE_URL}/api/creator/sign/confirm/{rid}?t={meta['confirmToken']}"
    try:
        await send_mail([{"email": senderEmail, "name": senderName}], f'Confirm your signature request: "{docTitle}"',
                        mail_html("Confirm and send", [f"Hi {e(senderName)},", f"Click the button to send <b>{e(docTitle)}</b> to <b>{e(recipientName)}</b> ({e(recipientEmail)}) for signature.",
                                  "You will get the signed PDF by email as soon as they sign. If you did not request this, ignore this email."], ("Confirm & send", confirm)))
    except HTTPException:
        raise HTTPException(502, "Could not email you the confirmation link. Check your email address and try again.")
    return {"id": rid, "confirm": True}


def page(title: str, text: str) -> Response:
    body = (f'<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>'
            f'<div style="font-family:Arial,sans-serif;max-width:520px;margin:80px auto;padding:24px;text-align:center">'
            f'<h1 style="color:#111827">{title}</h1><p style="color:#4b5563;font-size:17px;line-height:1.6">{text}</p>'
            f'<p><a href="{SITE_URL}/sign-pdf" style="color:#dc2626;font-weight:bold">Back to Sign PDF</a></p></div>')
    return Response(body, media_type="text/html")


@app.get("/sign/confirm/{rid}")
async def confirm_sign_request(rid: str, t: str = ""):
    p = sign_path(rid)
    e = html_lib.escape
    async with _sign_locks[rid]:
        meta = load_meta(p)
        if not secrets.compare_digest(t, meta.get("confirmToken", "")):
            return page("Invalid link", "This confirmation link is not valid.")
        if meta["status"] != "awaiting_sender":
            return page("Already sent ✅", f"{e(meta['recipientName'])} already has the signing link.")
        link = f"{SITE_URL}/sign-request?id={rid}"
        lines = [f"Hi {e(meta['recipientName'])},", f"<b>{e(meta['senderName'])}</b> ({e(meta['senderEmail'])}) has requested your signature on <b>{e(meta['docTitle'])}</b>."]
        if meta["message"]:
            lines.append(f"Message: <i>{e(meta['message'])}</i>")
        lines.append("Open the document, add your signature and submit. The signed PDF is emailed back automatically.")
        try:
            await send_mail([{"email": meta["recipientEmail"], "name": meta["recipientName"]}], f'{meta["senderName"]} requested your signature on "{meta["docTitle"]}"',
                            mail_html("Signature request", lines, ("Review & Sign", link)), reply_to={"email": meta["senderEmail"], "name": meta["senderName"]})
        except HTTPException:
            return page("Could not send", "The email service is busy. Please open this confirmation link again in a minute.")
        meta.update({"status": "sent", "confirmedAt": int(time.time())})
        save_meta(p, meta)
    return page("Sent ✅", f"We emailed <b>{e(meta['recipientName'])}</b> ({e(meta['recipientEmail'])}) a link to sign <b>{e(meta['docTitle'])}</b>. You will get the signed PDF by email.")


def public_meta(meta: dict) -> dict:
    return {k: meta.get(k) for k in ("id", "status", "senderName", "recipientName", "docTitle", "message", "areas", "createdAt", "signedAt", "signerName")}


@app.get("/sign/requests/{rid}")
async def get_sign_request(rid: str):
    meta = load_meta(sign_path(rid))
    if meta["status"] == "awaiting_sender":
        raise HTTPException(403, "The sender has not confirmed this request yet.")
    return public_meta(meta)


@app.get("/sign/requests/{rid}/pdf")
async def get_sign_pdf(rid: str, signed: bool = False):
    p = sign_path(rid)
    f = p / ("signed.pdf" if signed else "original.pdf")
    if not f.exists():
        raise HTTPException(404, "Signed document is not ready yet.")
    meta = load_meta(p)
    name = re.sub(r"[^\w.-]+", "_", ("signed-" if signed else "") + meta["docTitle"])[:80] + ".pdf"
    ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", name) or "document.pdf"
    disp = f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"
    return Response(f.read_bytes(), media_type="application/pdf", headers={"Content-Disposition": disp, "Cache-Control": "no-store"})


@app.post("/sign/requests/{rid}/complete")
async def complete_sign_request(request: Request, rid: str, pdf: UploadFile = File(...), signerName: str = Form(...), signerEmail: str = Form(...)):
    p = sign_path(rid)
    signerName, signerEmail = clean(signerName), clean(signerEmail).lower()
    if not signerName or not EMAIL_RE.match(signerEmail):
        raise HTTPException(400, "Please enter your name and a valid email.")
    data = await pdf.read(MAX_PDF * 2 + 1)
    if len(data) > MAX_PDF * 2 or not data.startswith(b"%PDF"):
        raise HTTPException(400, "Signed file is not a valid PDF.")
    async with _sign_locks[rid]:
        meta = load_meta(p)
        if meta["status"] == "signed":
            raise HTTPException(409, "This document has already been signed.")
        if meta["status"] != "sent":
            raise HTTPException(403, "The sender has not confirmed this request yet.")
        (p / "signed.pdf").write_bytes(data)
        meta.update({"status": "signed", "signedAt": int(time.time()), "signerName": signerName, "signerEmail": signerEmail,
                     "signerIp": request.headers.get("x-real-ip", "")})
        save_meta(p, meta)
    e = html_lib.escape
    fname = re.sub(r"[^\w.-]+", "_", "signed-" + meta["docTitle"])[:80] + ".pdf"
    dl = f"{SITE_URL}/api/creator/sign/requests/{rid}/pdf?signed=true"
    att = [{"content": base64.b64encode(data).decode(), "name": fname}] if len(data) <= 10 * 1024 * 1024 else None
    when = time.strftime("%d %b %Y, %H:%M", time.localtime(meta["signedAt"]))
    sent = {"sender": False, "signer": False}
    try:
        await send_mail([{"email": meta["senderEmail"], "name": meta["senderName"]}], f'Signed: "{meta["docTitle"]}" by {signerName}',
                        mail_html("Your document has been signed ✅", [f"<b>{e(signerName)}</b> ({e(signerEmail)}) signed <b>{e(meta['docTitle'])}</b> on {when}.",
                                  "The signed PDF is attached." if att else "Download the signed PDF with the button below."], ("Download signed PDF", dl)),
                        reply_to={"email": signerEmail, "name": signerName}, attachments=att)
        sent["sender"] = True
    except HTTPException:
        pass
    try:
        await send_mail([{"email": signerEmail, "name": signerName}], f'Your signed copy: "{meta["docTitle"]}"',
                        mail_html("Thanks for signing", [f"Here is your copy of <b>{e(meta['docTitle'])}</b>, signed on {when}. A copy was sent to {e(meta['senderName'])}."], ("Download signed PDF", dl)),
                        attachments=att)
        sent["signer"] = True
    except HTTPException:
        pass
    meta["emailed"] = sent
    save_meta(p, meta)
    return {"ok": True, "emailed": sent, "download": dl}


# ---------------------------------------------------------------- YouTube video / audio downloader
# yt-dlp (own venv, with the bgutil PO-token plugin talking to bgutil-pot.service on :4416).
# Finished files are served by nginx via X-Accel-Redirect from DL_DIR and removed after DL_TTL.

import shutil
import uuid
from urllib.parse import quote as url_quote

YTDLP = os.environ.get("YTDLP_BIN", "/opt/ytdl/venv/bin/yt-dlp")
# YouTube bot-checks the server IP; route yt-dlp through a proxy (e.g. local Cloudflare WARP SOCKS) when set.
YTDLP_NET = ["--proxy", os.environ["YTDLP_PROXY"]] if os.environ.get("YTDLP_PROXY") else []
DL_DIR = Path(os.environ.get("DL_DIR", "/var/cache/ytdl"))
DL_TTL = 3 * 3600
DL_PREFETCH_TTL = 30 * 60
DL_PREFETCH_MAX_SECONDS = 30 * 60
DL_MAX_SECONDS = 4 * 3600
DL_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)
DL_AUDIO = {"mp3-320": ("mp3", "320K"), "mp3-192": ("mp3", "192K"), "mp3-128": ("mp3", "128K"), "m4a": ("m4a", None)}
_dl_jobs: dict[str, dict] = {}
DL_WORKERS = int(os.environ.get("DL_CONCURRENCY", "4"))
_dl_sem = asyncio.Semaphore(DL_WORKERS)
_dl_info_sem = asyncio.Semaphore(int(os.environ.get("DL_INFO_CONCURRENCY", "4")))


def _dl_cleanup():
    now = time.time()
    for jid, j in list(_dl_jobs.items()):
        ttl = DL_PREFETCH_TTL if j.get("prefetch") else DL_TTL
        if now - j.get("finished", j["created"]) > ttl and j["state"] in ("done", "error"):
            _dl_jobs.pop(jid, None)
            shutil.rmtree(DL_DIR / jid, ignore_errors=True)
    if DL_DIR.is_dir():
        for d in DL_DIR.iterdir():
            try:
                if d.is_dir() and d.name not in _dl_jobs and now - d.stat().st_mtime > DL_TTL:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass


def _has_video(j: dict) -> bool:
    return any(f.get("height") and f.get("vcodec") not in (None, "none") and f.get("protocol") != "mhtml" for f in j.get("formats") or [])


async def _ytdlp_json(vid: str) -> dict:
    # YouTube sometimes answers a server request with no usable formats; a retry usually gets them.
    j: dict = {}
    for _ in range(3):
        j = await _ytdlp_json_once(vid)
        if _has_video(j):
            break
    return j


async def _ytdlp_json_once(vid: str) -> dict:
    async with _dl_info_sem:
        return await _ytdlp_json_run(vid)


async def _ytdlp_json_run(vid: str) -> dict:
    proc = await asyncio.create_subprocess_exec(
        YTDLP, *YTDLP_NET, "-J", "--no-warnings", "--no-playlist", "--ignore-no-formats-error", f"https://www.youtube.com/watch?v={vid}",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 90)
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(504, "YouTube took too long to answer. Please try again.")
    msg = err.decode(errors="ignore")
    if "not a bot" in msg:
        print(f"yt-dlp info {vid} bot-check: {msg[-300:]}", flush=True)
        raise HTTPException(503, "YouTube is busy right now. Please try again in a minute.")
    if proc.returncode != 0:
        print(f"yt-dlp info {vid} failed: {msg[-600:]}", flush=True)
        if "Private video" in msg or "Video unavailable" in msg:
            raise HTTPException(404, "This video is private or unavailable.")
        if "confirm your age" in msg or "age-restricted" in msg:
            raise HTTPException(400, "Age-restricted videos cannot be downloaded.")
        if "members-only" in msg.lower() or "join this channel" in msg.lower():
            raise HTTPException(400, "Members-only videos cannot be downloaded.")
        raise HTTPException(502, "Could not read this video from YouTube. Please try again.")
    return json.loads(out)


@app.on_event("startup")
async def _dl_cleanup_loop():
    async def loop():
        while True:
            _dl_cleanup()
            await asyncio.sleep(600)
    asyncio.create_task(loop())


def _dl_running() -> int:
    return sum(j["state"] in ("queued", "downloading", "processing") for j in _dl_jobs.values())


def _dl_find(vid: str, kind: str, quality: str) -> str | None:
    """A queued, running or finished job for the same file, so repeat requests start instantly."""
    for jid, j in _dl_jobs.items():
        if j.get("key") != (vid, kind, quality) or j["state"] == "error":
            continue
        if j["state"] != "done" or (DL_DIR / jid / j["file"]).is_file():
            return jid
    return None


def _dl_new(vid: str, kind: str, quality: str, ip: str, title: str, prefetch: bool = False) -> str:
    jid = uuid.uuid4().hex
    (DL_DIR / jid).mkdir(parents=True, exist_ok=True)
    os.chmod(DL_DIR, 0o755)
    os.chmod(DL_DIR / jid, 0o755)
    _dl_jobs[jid] = {"ip": ip, "state": "queued", "percent": 0, "title": title, "created": time.time(),
                     "key": (vid, kind, quality), "prefetch": prefetch}
    asyncio.create_task(_dl_run(jid, vid, kind, quality))
    return jid


DL_PREFETCH = {"video": ("video", "1080"), "audio": ("audio", "mp3-320")}


def _dl_prefetch(vid: str, title: str, tab: str, ip: str):
    # Start preparing the most likely choice (best quality up to 1080p, or MP3 320) the moment a link
    # is pasted, so clicking it downloads straight away. Never when the server is busy.
    if tab not in DL_PREFETCH or _dl_running() >= DL_WORKERS:
        return
    kind, quality = DL_PREFETCH[tab]
    if not _dl_find(vid, kind, quality):
        _dl_new(vid, kind, quality, ip, title, prefetch=True)


def _dl_cancel_prefetch(vid: str):
    """Drop unclaimed prefetch jobs, e.g. once the full info shows the video is long or can't be downloaded."""
    for j in list(_dl_jobs.values()):
        if j.get("prefetch") and j["key"][0] == vid and j["state"] != "error":
            j.update(cancelled=True, state="error", error="Cancelled.", finished=time.time())
            if j.get("proc") and j["proc"].returncode is None:
                j["proc"].kill()


def _dl_best_1080(info: dict) -> str | None:
    hs = [v["height"] for v in info["video"] if v["height"] <= 1080]
    return str(max(hs)) if hs else None


@app.get("/dl/meta")
async def dl_meta(url: str, request: Request, prefetch: str = ""):
    """Title and thumbnail in well under a second (YouTube oEmbed), shown while the full info loads."""
    vid = video_id_of(url)
    key = "dlm:" + vid
    res = cache_get(key)
    if not res:
        try:
            r = await client.get("https://www.youtube.com/oembed", params={"format": "json", "url": f"https://www.youtube.com/watch?v={vid}"}, timeout=5)
        except httpx.HTTPError:
            raise HTTPException(502, "Could not reach YouTube.")
        if r.status_code != 200:
            raise HTTPException(404, "Preview not available.")
        j = r.json()
        res = {"id": vid, "title": j.get("title") or vid, "channel": j.get("author_name") or "",
               "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"}
        cache_set(key, res, 3600)
    full = cache_get("dl:" + vid)
    if prefetch in DL_PREFETCH and not (full and (full["tooLong"] or full["duration"] > DL_PREFETCH_MAX_SECONDS)):
        _dl_prefetch(vid, res["title"], prefetch, _client_ip(request))
    return res


def _client_ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


@app.get("/dl/info")
async def dl_info(url: str, request: Request, prefetch: str = ""):
    vid = video_id_of(url)
    try:
        res = await _dl_info(vid)
    except HTTPException:
        _dl_cancel_prefetch(vid)
        raise
    if res["tooLong"] or res["duration"] > DL_PREFETCH_MAX_SECONDS:
        _dl_cancel_prefetch(vid)
    elif prefetch in DL_PREFETCH:
        _dl_prefetch(vid, res["title"], prefetch, _client_ip(request))
    return res


async def _dl_info(url: str) -> dict:
    vid = video_id_of(url)
    key = "dl:" + vid
    hit = cache_get(key)
    if hit:
        return hit
    j = await _ytdlp_json(vid)
    if j.get("is_live") or j.get("live_status") in ("is_live", "is_upcoming"):
        raise HTTPException(400, "Live streams can be downloaded after the stream has ended.")
    if j.get("live_status") == "post_live":
        raise HTTPException(400, "This stream just ended. YouTube is still processing it, please try again later.")
    fmts = j.get("formats") or []
    audio = max((f.get("filesize") or f.get("filesize_approx") or 0 for f in fmts if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")), default=0)
    if not _has_video(j):
        raise HTTPException(404, "This video is private, removed or not available for download.")
    sizes: dict[int, list[tuple[bool, int]]] = {}
    for f in fmts:
        h = f.get("height")
        if not h or f.get("vcodec") in (None, "none") or f.get("protocol") == "mhtml":
            continue
        # round up so e.g. a 1920x800 stream is offered as 1080p and _dl_args' "<=1080" still picks it
        h = next((x for x in reversed(DL_HEIGHTS) if x >= min(f.get("width") or h, h)), DL_HEIGHTS[0])
        size = f.get("filesize") or f.get("filesize_approx") or 0
        sizes.setdefault(h, []).append((str(f.get("vcodec", "")).startswith("avc1"), size))
    heights: dict[int, int] = {}
    for h, lst in sizes.items():
        # mirrors _dl_args: H.264 up to 1080p, otherwise the smallest (AV1/VP9) stream yt-dlp prefers
        pool = [sz for avc, sz in lst if sz and (avc or h > 1080)] or [sz for _, sz in lst if sz]
        heights[h] = (max(pool) if h <= 1080 else min(pool)) if pool else 0
    dur = int(j.get("duration") or 0)
    res = {
        "vertical": (j.get("height") or 0) > (j.get("width") or 0),
        "id": vid,
        "title": j.get("title") or vid,
        "channel": j.get("channel") or j.get("uploader") or "",
        "duration": dur,
        "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "video": [{"height": h, "size": (s + audio) if s else 0} for h, s in sorted(heights.items(), reverse=True)],
        "audio": [{"id": k, "size": int(dur * int(q[:-1]) * 125) if q else audio} for k, (_, q) in DL_AUDIO.items()],
        "tooLong": dur > DL_MAX_SECONDS,
    }
    cache_set(key, res, 900)
    return res


def _dl_args(kind: str, quality: str, outdir: Path) -> list[str]:
    base = ["--no-warnings", "--no-playlist", "--newline", "--no-mtime", "--restrict-filenames",
            "--match-filter", f"duration<={DL_MAX_SECONDS} & !is_live",
            "--progress-template", "download:PROG %(progress.downloaded_bytes)s %(progress.total_bytes,progress.total_bytes_estimate)s",
            "-o", str(outdir / "media.%(ext)s")]
    if kind == "audio":
        ext, q = DL_AUDIO[quality]
        if ext == "m4a":
            return base + ["-f", "ba[ext=m4a]/ba/b", "-x", "--audio-format", "m4a"]
        return base + ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", q,
                       "--postprocessor-args", "ExtractAudio:-compression_level 9", "--embed-thumbnail", "--embed-metadata"]
    # "res" is the smaller side, so this works for wide and vertical (Shorts) videos alike.
    # H.264 is preferred where YouTube has it (up to 1080p); above that it only offers VP9/AV1.
    return base + ["-f", "bv*+ba[ext=m4a]/bv*+ba/b", "-S", f"res:{int(quality)},vcodec:h264", "--merge-output-format", "mp4"]


async def _dl_run(jid: str, vid: str, kind: str, quality: str):
    async with _dl_sem:
        try:
            if not _dl_jobs[jid].get("cancelled"):
                await _dl_attempt(jid, vid, kind, quality, 1)
        except Exception as e:  # never leave a job stuck "downloading"
            print(f"yt-dlp download {vid} crashed: {e!r}", flush=True)
            _dl_jobs[jid].update(state="error", error="Download failed. Please try again.", finished=time.time())
        if _dl_jobs[jid]["state"] == "error":
            shutil.rmtree(DL_DIR / jid, ignore_errors=True)


async def _dl_attempt(jid: str, vid: str, kind: str, quality: str, attempt: int):
    job = _dl_jobs[jid]
    outdir = DL_DIR / jid
    if job.get("cancelled"):  # cancelled while waiting to retry
        return
    job["state"] = "downloading"
    job["percent"] = 0
    proc = await asyncio.create_subprocess_exec(
        YTDLP, *YTDLP_NET, *_dl_args(kind, quality, outdir), f"https://www.youtube.com/watch?v={vid}",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    job["proc"] = proc
    streams, last_done, tail = 1 if kind == "audio" else 2, 0, deque(maxlen=20)
    stream = 0
    try:
        async def read():
            nonlocal stream, last_done
            assert proc.stdout
            async for raw in proc.stdout:
                line = raw.decode(errors="ignore").strip()
                tail.append(line)
                if line.startswith("PROG "):
                    parts = line.split()
                    try:
                        done, total = int(parts[1]), int(float(parts[2]))
                    except (ValueError, IndexError):
                        continue
                    if done < last_done:
                        stream = min(stream + 1, streams - 1)
                    last_done = done
                    if total:
                        job["percent"] = round(min(99, (stream + done / total) / streams * 100), 1)
                elif line.startswith(("[Merger]", "[ExtractAudio]", "[VideoConvertor]", "[EmbedThumbnail]")):
                    job["state"] = "processing"
                    job["percent"] = 99
        await asyncio.wait_for(asyncio.gather(read(), proc.wait()), 3600)
    except asyncio.TimeoutError:
        proc.kill()
        job.update(state="error", error="The download took too long. Please try a lower quality.")
        return
    if job.get("cancelled"):
        job.update(state="error", error="Cancelled.", finished=time.time())
        return
    msg = " ".join(tail)
    if "does not pass filter" in msg:
        job.update(state="error", error="Videos longer than 4 hours and live streams cannot be downloaded.", finished=time.time())
        return
    files = [f for f in outdir.glob("media.*") if f.suffix not in (".part", ".ytdl", ".webp", ".jpg") and ".f" not in f.stem]
    if (proc.returncode != 0 or not files) and attempt < 3:
        print(f"yt-dlp download {vid} {kind} {quality} attempt {attempt} failed: {' | '.join(list(tail)[-3:])[-500:]}", flush=True)
        await asyncio.sleep(1)
        return await _dl_attempt(jid, vid, kind, quality, attempt + 1)
    if proc.returncode != 0 or not files:
        err = "YouTube refused this download. Please try again in a minute." if "403" in msg else "Download failed. Please try another quality."
        job.update(state="error", error=err, finished=time.time())
        shutil.rmtree(outdir, ignore_errors=True)
        return
    f = max(files, key=lambda p: p.stat().st_size)
    f.chmod(0o644)
    label = f"{await _dl_height(f) or quality}p" if kind == "video" else quality
    safe = re.sub(r'[\\/:*?"<>|\r\n]+', " ", job["title"]).strip()[:120] or vid
    job.update(state="done", percent=100, file=f.name, size=f.stat().st_size, filename=f"{safe} ({label}){f.suffix}", finished=time.time())


async def _dl_height(f: Path) -> int | None:
    """The quality bucket of the file actually downloaded (it can be lower than the one asked for)."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(f),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    try:
        w, h = (int(x) for x in out.decode().strip().split(",")[:2])
    except ValueError:
        return None
    return next((x for x in reversed(DL_HEIGHTS) if x >= min(w, h)), DL_HEIGHTS[0])


@app.post("/dl/start")
async def dl_start(request: Request):
    body = await request.json()
    vid = video_id_of(str(body.get("url", "")))
    kind = body.get("kind")
    quality = str(body.get("quality", ""))
    if kind == "video" and not (quality.isdigit() and int(quality) in DL_HEIGHTS):
        raise HTTPException(400, "Unknown video quality.")
    if kind == "audio" and quality not in DL_AUDIO:
        raise HTTPException(400, "Unknown audio format.")
    if kind not in ("video", "audio"):
        raise HTTPException(400, "Choose video or audio.")
    ip = _client_ip(request)
    _dl_cleanup()
    info = cache_get("dl:" + vid)
    if info and info["tooLong"]:
        raise HTTPException(400, "Videos longer than 4 hours cannot be downloaded.")
    jid = _dl_find(vid, kind, quality)
    if not jid and kind == "video" and info and quality == _dl_best_1080(info):
        jid = _dl_find(vid, "video", "1080")  # the prefetched "best up to 1080p" is exactly this file
    if jid:
        _dl_jobs[jid].update(prefetch=False)
        return {"job": jid}
    active = [j for j in _dl_jobs.values() if j["ip"] == ip and not j.get("prefetch") and j["state"] in ("queued", "downloading", "processing")]
    if len(active) >= 4:
        raise HTTPException(429, "You already have 4 downloads running. Please wait for one to finish.")
    # Don't wait for the slow full info: the download reads the video itself and enforces the limits.
    title = (info or cache_get("dlm:" + vid) or {}).get("title") or vid
    return {"job": _dl_new(vid, kind, quality, ip, title)}


@app.get("/dl/status/{jid}")
async def dl_status(jid: str):
    _dl_cleanup()
    j = _dl_jobs.get(jid)
    if not j:
        raise HTTPException(404, "This download has expired. Please start it again.")
    return {k: j.get(k) for k in ("state", "percent", "error", "size", "filename")}


@app.get("/dl/file/{jid}")
async def dl_file(jid: str):
    _dl_cleanup()
    j = _dl_jobs.get(jid)
    if not j or j.get("state") != "done" or not re.fullmatch(r"[0-9a-f]{32}", jid):
        raise HTTPException(404, "This download has expired. Please start it again.")
    name = j["filename"]
    ascii_name = re.sub(r"[^\w .()-]+", "_", name.encode("ascii", "ignore").decode()).strip() or "download" + Path(j["file"]).suffix
    count_event("downloads")
    return Response(headers={
        "X-Accel-Redirect": f"/_ytdl/{jid}/{j['file']}",
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{url_quote(name)}",
        "Content-Type": "application/octet-stream",
    })


# ---------------------------------------------------------------- accounts: users, admins, email OTP password reset
# SQLite in DATA_DIR/auth.db. Admins come from ADMIN_EMAILS; they set their password with the email OTP flow.

import hashlib
import hmac
import sqlite3

ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "shivlalbainslaofficial@gmail.com,ajeetbainslaofficial@gmail.com").split(",") if e.strip()}
SESSION_COOKIE = "bt_session"
COOKIE_PATH = os.environ.get("AUTH_COOKIE_PATH", "/api/creator")
SESSION_DAYS = 30
OTP_MINUTES = 10


def _db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DATA_DIR / "auth.db", timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _auth_init():
    with _db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL DEFAULT '',
            pw TEXT, blocked INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, last_login REAL);
        CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS otps (email TEXT PRIMARY KEY, code TEXT NOT NULL, expires REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0, sent REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0);
        """)
        for e in ADMIN_EMAILS:
            con.execute("INSERT OR IGNORE INTO users (email, name, created) VALUES (?, 'Admin', ?)", (e, time.time()))


_auth_init()


def count_event(name: str):
    try:
        with _db() as con:
            con.execute("INSERT INTO counters (name, value) VALUES (?, 1) ON CONFLICT(name) DO UPDATE SET value = value + 1", (name,))
    except sqlite3.Error:
        pass


def _hash_pw(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${h.hex()}"


def _check_pw(pw: str, stored: str | None) -> bool:
    try:
        _, salt, h = (stored or "").split("$")
        return hmac.compare_digest(hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex(), h)
    except ValueError:
        return False


def _otp_hash(email: str, code: str) -> str:
    return hashlib.sha256(f"{email}:{code}".encode()).hexdigest()


def _public_user(u) -> dict:
    return {"id": u["id"], "email": u["email"], "name": u["name"], "role": "admin" if u["email"] in ADMIN_EMAILS else "user",
            "blocked": bool(u["blocked"]), "created": u["created"], "lastLogin": u["last_login"], "hasPassword": bool(u["pw"])}


def _valid_pw(pw) -> str:
    if not isinstance(pw, str) or len(pw) < 8 or len(pw) > 200:
        raise HTTPException(400, "Password must be at least 8 characters.")
    return pw


def _valid_email(email) -> str:
    email = (email or "").strip().lower() if isinstance(email, str) else ""
    if not EMAIL_RE.match(email) or len(email) > 200:
        raise HTTPException(400, "Please enter a valid email address.")
    return email


def _login_response(con, user_id: int, data: dict) -> JSONResponse:
    token = secrets.token_urlsafe(32)
    now = time.time()
    con.execute("DELETE FROM sessions WHERE expires < ?", (now,))
    con.execute("INSERT INTO sessions (token, user_id, expires) VALUES (?, ?, ?)", (hashlib.sha256(token.encode()).hexdigest(), user_id, now + SESSION_DAYS * 86400))
    con.execute("UPDATE users SET last_login = ? WHERE id = ?", (now, user_id))
    res = JSONResponse(data)
    res.set_cookie(SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, secure=True, samesite="lax", path=COOKIE_PATH)
    return res


def current_user(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with _db() as con:
        u = con.execute("SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = ? AND s.expires > ?",
                        (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
    return u if u and not u["blocked"] else None


def require_admin(request: Request):
    u = current_user(request)
    if not u:
        raise HTTPException(401, "Please log in.")
    if u["email"] not in ADMIN_EMAILS:
        raise HTTPException(403, "Admins only.")
    return u


@app.post("/auth/signup")
async def auth_signup(body: dict):
    email, pw = _valid_email(body.get("email")), _valid_pw(body.get("password"))
    name = str(body.get("name") or "").strip()[:80]
    with _db() as con:
        if con.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise HTTPException(409, "An account with this email already exists. Please log in or reset your password.")
        cur = con.execute("INSERT INTO users (email, name, pw, created) VALUES (?, ?, ?, ?)", (email, name, _hash_pw(pw), time.time()))
        u = con.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _login_response(con, u["id"], {"user": _public_user(u)})


_login_fails: dict[str, deque] = defaultdict(deque)
LOGIN_MAX_FAILS, LOGIN_LOCK_SECONDS = 10, 15 * 60


@app.post("/auth/login")
async def auth_login(request: Request, body: dict):
    email, pw = _valid_email(body.get("email")), str(body.get("password") or "")
    now, fails = time.time(), _login_fails[f"{_client_ip(request)}|{email}"]
    while fails and fails[0] < now - LOGIN_LOCK_SECONDS:
        fails.popleft()
    if len(fails) >= LOGIN_MAX_FAILS:
        raise HTTPException(429, "Too many wrong passwords. Please wait 15 minutes or use “Forgot password”.")
    with _db() as con:
        u = con.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if u and not u["pw"]:
            raise HTTPException(400, "No password is set for this account yet. Use “Forgot password” to get an OTP on your email.")
        if not u or not _check_pw(pw, u["pw"]):
            fails.append(now)
            if len(_login_fails) > 5000:
                for k in [k for k, v in _login_fails.items() if not v or v[-1] < now - LOGIN_LOCK_SECONDS]:
                    del _login_fails[k]
                if len(_login_fails) > 5000:
                    _login_fails.clear()
            raise HTTPException(401, "Wrong email or password.")
        fails.clear()
        if u["blocked"]:
            raise HTTPException(403, "This account has been blocked. Please contact support.")
        return _login_response(con, u["id"], {"user": _public_user(u)})


@app.post("/auth/logout")
async def auth_logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with _db() as con:
            con.execute("DELETE FROM sessions WHERE token = ?", (hashlib.sha256(token.encode()).hexdigest(),))
    res = JSONResponse({"ok": True})
    res.delete_cookie(SESSION_COOKIE, path=COOKIE_PATH, secure=True, httponly=True, samesite="lax")
    return res


@app.get("/auth/me")
async def auth_me(request: Request):
    u = current_user(request)
    return {"user": _public_user(u) if u else None}


_forgot_sent: dict[str, float] = {}


@app.post("/auth/forgot")
async def auth_forgot(body: dict):
    email = _valid_email(body.get("email"))
    now = time.time()
    if _forgot_sent.get(email, 0) > now - 60:
        raise HTTPException(429, "Please wait a minute before asking for a new OTP.")
    if len(_forgot_sent) > 5000:
        for k in [k for k, t in _forgot_sent.items() if t < now - 60]:
            del _forgot_sent[k]
    _forgot_sent[email] = now
    with _db() as con:
        u = con.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if not u or u["blocked"]:
            return {"ok": True}
        code = f"{secrets.randbelow(1_000_000):06d}"
        now = time.time()
        con.execute("INSERT OR REPLACE INTO otps (email, code, expires, tries, sent) VALUES (?, ?, ?, 0, ?)", (email, _otp_hash(email, code), now + OTP_MINUTES * 60, now))
    await send_mail([{"email": email}], f"{code} is your Bainsla Tools password reset code",
                    mail_html("Reset your password", [f"Your one-time code is <b style='font-size:26px;letter-spacing:4px'>{code}</b>",
                                                      f"It expires in {OTP_MINUTES} minutes. If you didn't ask for this, you can ignore this email."],
                              footer="Sent by tools.bainslamusic.com"), sender_name="Bainsla Tools")
    return {"ok": True}


@app.post("/auth/reset")
async def auth_reset(body: dict):
    email, pw = _valid_email(body.get("email")), _valid_pw(body.get("password"))
    code = re.sub(r"\D", "", str(body.get("otp") or ""))
    with _db() as con:
        o = con.execute("SELECT * FROM otps WHERE email = ?", (email,)).fetchone()
        if not o or o["expires"] < time.time() or o["tries"] >= 5:
            raise HTTPException(400, "This OTP has expired. Please ask for a new one.")
        wrong = not hmac.compare_digest(o["code"], _otp_hash(email, code))
        if wrong:
            con.execute("UPDATE otps SET tries = tries + 1 WHERE email = ?", (email,))
    if wrong:
        raise HTTPException(400, "Wrong OTP. Please check the code in your email.")
    with _db() as con:
        u = con.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if not u or u["blocked"]:
            raise HTTPException(400, "This OTP has expired. Please ask for a new one.")
        con.execute("DELETE FROM otps WHERE email = ?", (email,))
        for k in [k for k in _login_fails if k.split("|", 1)[1] == email]:
            del _login_fails[k]
        con.execute("DELETE FROM sessions WHERE user_id = ?", (u["id"],))
        con.execute("UPDATE users SET pw = ? WHERE id = ?", (_hash_pw(pw), u["id"]))
        u = con.execute("SELECT * FROM users WHERE id = ?", (u["id"],)).fetchone()
        return _login_response(con, u["id"], {"user": _public_user(u)})


@app.post("/auth/change-password")
async def auth_change_password(request: Request, body: dict):
    u = current_user(request)
    if not u:
        raise HTTPException(401, "Please log in.")
    if not _check_pw(str(body.get("current") or ""), u["pw"]):
        raise HTTPException(400, "Current password is wrong.")
    pw = _valid_pw(body.get("password"))
    with _db() as con:
        con.execute("UPDATE users SET pw = ? WHERE id = ?", (_hash_pw(pw), u["id"]))
        con.execute("DELETE FROM sessions WHERE user_id = ?", (u["id"],))
        return _login_response(con, u["id"], {"ok": True})


@app.get("/admin/stats")
async def admin_stats(request: Request):
    require_admin(request)
    week = time.time() - 7 * 86400
    with _db() as con:
        users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        new7 = con.execute("SELECT COUNT(*) FROM users WHERE created > ?", (week,)).fetchone()[0]
        active7 = con.execute("SELECT COUNT(*) FROM users WHERE last_login > ?", (week,)).fetchone()[0]
        blocked = con.execute("SELECT COUNT(*) FROM users WHERE blocked = 1").fetchone()[0]
        counters = {r["name"]: r["value"] for r in con.execute("SELECT * FROM counters")}
        dist_total = con.execute("SELECT COUNT(*) FROM dist_requests").fetchone()[0]
        dist_new = con.execute("SELECT COUNT(*) FROM dist_requests WHERE status = 'new'").fetchone()[0]
    sign_total = sum(1 for p in SIGN_DIR.iterdir() if p.is_dir()) if SIGN_DIR.exists() else 0
    return {"users": users, "newUsers7d": new7, "activeUsers7d": active7, "blocked": blocked, "signRequests": sign_total,
            "downloads": counters.get("downloads", 0), "thumbnails": counters.get("thumbnails", 0),
            "activeDownloads": sum(1 for j in _dl_jobs.values() if j.get("state") in ("queued", "downloading")),
            "studio": {t: counters.get("studio:" + t, 0) for t in sorted(STUDIO_TOOLS)},
            "studioActive": sum(1 for j in _studio_jobs.values() if j["state"] in ("queued", "running")),
            "distRequests": dist_total, "distNew": dist_new}


@app.get("/admin/users")
async def admin_users(request: Request, q: str = "", page: int = 1):
    require_admin(request)
    page = max(1, page)
    like = "%" + re.sub(r"([\\%_])", r"\\\1", q.strip().lower()) + "%"
    where = "email LIKE ? ESCAPE '\\' OR lower(name) LIKE ? ESCAPE '\\'"
    with _db() as con:
        total = con.execute(f"SELECT COUNT(*) FROM users WHERE {where}", (like, like)).fetchone()[0]
        rows = con.execute(f"SELECT * FROM users WHERE {where} ORDER BY created DESC LIMIT 50 OFFSET ?",
                           (like, like, (page - 1) * 50)).fetchall()
    return {"total": total, "page": page, "items": [_public_user(r) for r in rows]}


@app.post("/admin/users/{uid}/block")
async def admin_block(request: Request, uid: int, body: dict):
    require_admin(request)
    with _db() as con:
        u = con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if not u:
            raise HTTPException(404, "User not found.")
        if u["email"] in ADMIN_EMAILS:
            raise HTTPException(400, "Admins can't be blocked.")
        blocked = 1 if body.get("blocked") else 0
        con.execute("UPDATE users SET blocked = ? WHERE id = ?", (blocked, uid))
        if blocked:
            con.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
        u = con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return {"user": _public_user(u)}


# ---------------------------------------------------------------- Audio Studio: stems, mastering, Suno links, distribution requests
# Stems run Demucs (CPU) in its own venv, one job at a time; mastering runs server ffmpeg. Outputs live in STUDIO_DIR
# and are removed STUDIO_TTL after they finish. Usage is counted in `counters` as "studio:<tool>".

from fastapi.responses import FileResponse

STUDIO_DIR = Path(os.environ.get("STUDIO_DIR", "/var/cache/audio-studio"))
STUDIO_TTL = 3600
STUDIO_MAX_BYTES = 40 * 1024 * 1024
STUDIO_MAX_SECONDS = 10 * 60
STUDIO_MAX_QUEUE = 8
DEMUCS_PY = os.environ.get("DEMUCS_PY", "/opt/stems/venv/bin/python")
DEMUCS_THREADS = os.environ.get("DEMUCS_THREADS", "3")
STUDIO_TOOLS = {"stem-splitter", "audio-mastering", "audio-normalizer", "track-analyzer", "suno-lyrics-formatter",
                "remix-variations", "suno-downloader", "music-distribution"}
_studio_jobs: dict[str, dict] = {}
_stem_sem = asyncio.Semaphore(1)
_master_sem = asyncio.Semaphore(2)
_STEM_LABELS = {"vocals": "Vocals", "no_vocals": "Instrumental", "drums": "Drums", "bass": "Bass", "other": "Other (melody)"}
MASTER_PRESETS = {
    # warm: gentle low shelf, softened top, slow glue compression, light saturation
    "warmth": "highpass=f=25,bass=g=2.5:f=110:w=0.8,equalizer=f=3200:t=q:w=1.2:g=-1,treble=g=-0.5:f=12000,"
              "acompressor=threshold=-18dB:ratio=2.5:attack=30:release=250:makeup=1.5,asoftclip=type=tanh:threshold=0.95,"
              "extrastereo=m=1.1",
    # precise: tighter low end, mud cut, crisp highs, faster compression, wider image
    "precision": "highpass=f=30,equalizer=f=280:t=q:w=1:g=-1.5,bass=g=1:f=60:w=0.6,equalizer=f=4500:t=q:w=1:g=1,"
                 "treble=g=2.5:f=9000,acompressor=threshold=-20dB:ratio=3:attack=10:release=120:makeup=1.5,"
                 "extrastereo=m=1.25",
}
MASTER_TARGETS = {"-14": -14.0, "-11": -11.0, "-9": -9.0}


def _studio_count(tool: str):
    if tool in STUDIO_TOOLS:
        count_event("studio:" + tool)


def _studio_cleanup():
    now = time.time()
    for jid, j in list(_studio_jobs.items()):
        if j["state"] in ("done", "error") and now - j.get("finished", now) > STUDIO_TTL:
            shutil.rmtree(STUDIO_DIR / jid, ignore_errors=True)
            _studio_jobs.pop(jid, None)
    if STUDIO_DIR.exists():
        for p in STUDIO_DIR.iterdir():
            if p.name not in _studio_jobs and now - p.stat().st_mtime > STUDIO_TTL:
                shutil.rmtree(p, ignore_errors=True)


def _job_save(jid: str):
    """Keep job state on disk so queued/finished jobs survive an API restart."""
    j, d = _studio_jobs.get(jid), STUDIO_DIR / jid
    if not j or not d.is_dir():
        return
    try:
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(j))
        tmp.replace(d / "job.json")
    except OSError:
        pass


def _studio_resume():
    if not STUDIO_DIR.is_dir():
        return
    for p in STUDIO_DIR.glob("*/job.json"):
        jid = p.parent.name
        try:
            j = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if not re.fullmatch(r"[0-9a-f]{32}", jid) or j.get("tool") not in ("stem-splitter", "audio-mastering"):
            continue
        if j.get("state") in ("done", "error"):
            _studio_jobs[jid] = j
            continue
        src = next(iter(sorted(p.parent.glob("source*"))), None)
        params = j.get("params") or {}
        if not src or not params:
            continue
        shutil.rmtree(p.parent / "out", ignore_errors=True)
        j.update(state="queued", percent=0)
        _studio_jobs[jid] = j
        print(f"studio: resuming {j['tool']} job {jid}", flush=True)
        if j["tool"] == "stem-splitter":
            asyncio.create_task(_stems_run(jid, src, int(params.get("stems", 2))))
        else:
            asyncio.create_task(_master_run(jid, src, str(params.get("preset")), float(params.get("target", -14.0))))


@app.on_event("startup")
async def _studio_cleanup_loop():
    _studio_resume()

    async def loop():
        while True:
            _studio_cleanup()
            await asyncio.sleep(300)
    asyncio.create_task(loop())


class _Interrupted(Exception):
    """A studio subprocess was stopped by a service stop/restart; the job resumes on the next start."""


def _check_interrupted(proc):
    if proc.returncode is not None and -proc.returncode in (signal.SIGTERM, signal.SIGINT):
        raise _Interrupted()


async def _run(args: list[str], timeout: int, env: dict | None = None, on_err_line=None) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=env)
    tail = deque(maxlen=40)

    async def read():
        buf = b""
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for line in parts:
                s = line.decode(errors="ignore")
                tail.append(s)
                if on_err_line:
                    on_err_line(s)
    try:
        await asyncio.wait_for(asyncio.gather(read(), proc.wait()), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "timeout"
    _check_interrupted(proc)
    return proc.returncode, "\n".join(tail)


async def _probe_seconds(path: Path) -> float:
    proc = await asyncio.create_subprocess_exec("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path),
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    try:
        return float(out.decode().strip())
    except ValueError:
        return 0.0


async def _loudness(path: Path, target: float = -14.0, tp: float = -1.0) -> dict:
    """Integrated loudness (LUFS) and true peak (dBTP) via ffmpeg loudnorm analysis."""
    proc = await asyncio.create_subprocess_exec("ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
                                                f"loudnorm=I={target}:TP={tp}:LRA=11:print_format=json", "-f", "null", "-",
                                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await asyncio.wait_for(proc.communicate(), 300)
    _check_interrupted(proc)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err.decode(errors="ignore"))
    if not m:
        raise RuntimeError("Could not analyse loudness.")
    return json.loads(m.group(0))


async def _studio_upload(file: UploadFile, jid: str) -> Path:
    d = STUDIO_DIR / jid
    d.mkdir(parents=True, exist_ok=True)
    ext = (Path(file.filename or "").suffix.lower() or ".audio")[:8]
    src = d / ("source" + re.sub(r"[^.\w]", "", ext))
    size = 0
    with src.open("wb") as f:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > STUDIO_MAX_BYTES:
                shutil.rmtree(d, ignore_errors=True)
                raise HTTPException(413, "File is too large. The limit is 40 MB.")
            f.write(chunk)
    secs = await _probe_seconds(src)
    if secs <= 0:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, "This file doesn't look like audio. Try MP3, WAV, M4A or FLAC.")
    if secs > STUDIO_MAX_SECONDS:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, "Songs up to 10 minutes are supported.")
    return src


def _studio_new_job(request: Request, tool: str, name: str) -> str:
    _studio_cleanup()
    ip = _client_ip(request)
    active = [j for j in _studio_jobs.values() if j["state"] in ("queued", "running")]
    if any(j["ip"] == ip and j["tool"] == tool for j in active):
        raise HTTPException(429, "You already have a job running. Please wait for it to finish.")
    if sum(1 for j in active if j["tool"] == tool) >= STUDIO_MAX_QUEUE:
        raise HTTPException(503, "The studio is busy right now. Please try again in a few minutes.")
    jid = uuid.uuid4().hex
    _studio_jobs[jid] = {"tool": tool, "ip": ip, "state": "queued", "percent": 0, "created": time.time(), "name": name,
                         "outputs": [], "error": None}
    return jid


def _studio_fail(jid: str, msg: str):
    j = _studio_jobs.get(jid)
    if j:
        j.update(state="error", error=msg, finished=time.time())
        _job_save(jid)


async def _stems_run(jid: str, src: Path, stems: int):
    j = _studio_jobs[jid]
    d = STUDIO_DIR / jid
    try:
        async with _stem_sem:
            j.update(state="running", started=time.time())
            wav = d / "input.wav"
            code, _ = await _run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", "-ac", "2", "-ar", "44100", str(wav)], 300)
            if code != 0:
                return _studio_fail(jid, "Could not read this audio file.")

            def prog(line: str):
                m = re.search(r"(\d{1,3})%\|", line)
                if m:
                    j["percent"] = min(99, int(m.group(1)))
            env = {**os.environ, "OMP_NUM_THREADS": DEMUCS_THREADS, "MKL_NUM_THREADS": DEMUCS_THREADS,
                   "TORCH_HOME": os.environ.get("DEMUCS_TORCH_HOME", "/opt/stems/torch")}
            args = ["nice", "-n", "10", DEMUCS_PY, "-m", "demucs", "-n", "htdemucs", "-j", "1", "--mp3", "--mp3-bitrate", "320",
                    "-o", str(d / "out"), "--filename", "{stem}.{ext}"]
            if stems == 2:
                args += ["--two-stems", "vocals"]
            code, tail = await _run([*args, str(wav)], 45 * 60, env=env, on_err_line=prog)
            if code != 0:
                print(f"demucs {jid} failed: {tail[-800:]}", flush=True)
                return _studio_fail(jid, "Separation failed. Please try another file.")
            outs = []
            base = d / "out" / "htdemucs"
            for key in (["vocals", "no_vocals"] if stems == 2 else ["vocals", "drums", "bass", "other"]):
                p = base / f"{key}.mp3"
                if p.exists():
                    p.rename(d / f"{key}.mp3")
                    outs.append({"file": f"{key}.mp3", "label": _STEM_LABELS[key], "size": (d / f"{key}.mp3").stat().st_size})
            shutil.rmtree(d / "out", ignore_errors=True)
            wav.unlink(missing_ok=True)
            if not outs:
                return _studio_fail(jid, "Separation failed. Please try another file.")
            j.update(state="done", percent=100, outputs=outs, finished=time.time())
            _job_save(jid)
            src.unlink(missing_ok=True)
    except _Interrupted:
        print(f"stems {jid} interrupted by shutdown; will resume", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"stems {jid} crashed: {e!r}", flush=True)
        _studio_fail(jid, "Separation failed. Please try again.")


@app.post("/studio/stems")
async def studio_stems(request: Request, file: UploadFile = File(...), stems: int = Form(2)):
    if stems not in (2, 4):
        raise HTTPException(400, "Choose 2 or 4 stems.")
    jid = _studio_new_job(request, "stem-splitter", file.filename or "song")
    try:
        src = await _studio_upload(file, jid)
    except HTTPException:
        _studio_jobs.pop(jid, None)
        raise
    _studio_count("stem-splitter")
    _studio_jobs[jid]["params"] = {"stems": stems}
    _job_save(jid)
    asyncio.create_task(_stems_run(jid, src, stems))
    return {"job": jid}


async def _master_run(jid: str, src: Path, preset: str, target: float):
    j = _studio_jobs[jid]
    d = STUDIO_DIR / jid
    try:
        async with _master_sem:
            j.update(state="running", started=time.time(), percent=10)
            before = await _loudness(src)
            chain = MASTER_PRESETS[preset]
            j["percent"] = 35
            tmp = d / "eq.wav"
            code, tail = await _run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", "-ac", "2", "-af", chain, "-ar", "48000",
                                     "-c:a", "pcm_f32le", str(tmp)], 600)
            if code != 0:
                print(f"master {jid} chain failed: {tail[-500:]}", flush=True)
                return _studio_fail(jid, "Mastering failed. Please try another file.")
            m = await _loudness(tmp, target, -1.2)
            j["percent"] = 60
            ln = (f"loudnorm=I={target}:TP=-1.2:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
                  f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true")
            post = f"{ln},aresample=44100,alimiter=limit=0.87:attack=5:release=50:level=disabled,aformat=sample_fmts=s16:channel_layouts=stereo"
            wav = d / "mastered.wav"
            code, tail = await _run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp), "-af", post, "-c:a", "pcm_s16le", str(wav)], 600)
            tmp.unlink(missing_ok=True)
            if code != 0:
                print(f"master {jid} loudnorm failed: {tail[-500:]}", flush=True)
                return _studio_fail(jid, "Mastering failed. Please try another file.")
            j["percent"] = 85
            mp3 = d / "mastered.mp3"
            await _run(["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-c:a", "libmp3lame", "-b:a", "320k", str(mp3)], 600)
            after = await _loudness(wav)
            outs = [{"file": "mastered.mp3", "label": "MP3 320 kbps", "size": mp3.stat().st_size},
                    {"file": "mastered.wav", "label": "WAV 16-bit", "size": wav.stat().st_size}]
            j.update(state="done", percent=100, outputs=outs, finished=time.time(),
                     report={"beforeLufs": float(before["input_i"]), "beforeTp": float(before["input_tp"]),
                             "afterLufs": float(after["input_i"]), "afterTp": float(after["input_tp"])})
            _job_save(jid)
            src.unlink(missing_ok=True)
    except _Interrupted:
        print(f"master {jid} interrupted by shutdown; will resume", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"master {jid} crashed: {e!r}", flush=True)
        _studio_fail(jid, "Mastering failed. Please try again.")


@app.post("/studio/master")
async def studio_master(request: Request, file: UploadFile = File(...), preset: str = Form("warmth"), target: str = Form("-14")):
    if preset not in MASTER_PRESETS or target not in MASTER_TARGETS:
        raise HTTPException(400, "Unknown preset or loudness target.")
    jid = _studio_new_job(request, "audio-mastering", file.filename or "song")
    try:
        src = await _studio_upload(file, jid)
    except HTTPException:
        _studio_jobs.pop(jid, None)
        raise
    _studio_count("audio-mastering")
    _studio_jobs[jid]["params"] = {"preset": preset, "target": MASTER_TARGETS[target]}
    _job_save(jid)
    asyncio.create_task(_master_run(jid, src, preset, MASTER_TARGETS[target]))
    return {"job": jid}


@app.get("/studio/job/{jid}")
async def studio_job(jid: str):
    j = _studio_jobs.get(jid)
    if not j:
        raise HTTPException(404, "This job has expired. Please upload the file again.")
    ahead = 0
    if j["state"] == "queued":
        ahead = sum(1 for x in _studio_jobs.values() if x["tool"] == j["tool"] and x["state"] in ("queued", "running")
                    and x["created"] < j["created"])
    return {"state": j["state"], "percent": j["percent"], "error": j["error"], "ahead": ahead,
            "outputs": [{"file": o["file"], "label": o["label"], "size": o["size"]} for o in j["outputs"]], "report": j.get("report")}


@app.get("/studio/file/{jid}/{name}")
async def studio_file(jid: str, name: str):
    j = _studio_jobs.get(jid)
    if not j or j["state"] != "done" or not re.fullmatch(r"[0-9a-f]{32}", jid) or name not in {o["file"] for o in j["outputs"]}:
        raise HTTPException(404, "This file has expired. Please process the song again.")
    base = re.sub(r"[^\w .()-]+", "_", Path(j["name"]).stem.encode("ascii", "ignore").decode()).strip()[:80] or "song"
    path = STUDIO_DIR / jid / name
    return FileResponse(path, media_type="audio/mpeg" if name.endswith(".mp3") else "audio/wav",
                        filename=f"{base} - {Path(name).stem.replace('no_vocals', 'instrumental')}{path.suffix}")


# Suno: public song pages expose title, artist and cover; audio comes from the public clip API.

SUNO_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


async def _suno_share_target(key: str) -> str:
    """Song id that a suno.com/s/<key> share link opens, or "" if it opens none."""
    ck = "suno-share:" + key
    hit = cache_get(ck)
    if hit is not None:
        return hit
    try:
        r = await client.get(f"https://suno.com/s/{key}", follow_redirects=True, timeout=15)
        m = SUNO_ID.search(str(r.url)) if r.status_code == 200 else None
    except httpx.HTTPError:
        raise HTTPException(502, "Suno didn't answer. Please try again.")
    sid = m.group(0) if m else ""
    cache_set(ck, sid, 1800)
    return sid


async def _suno_clip(url: str, share: str = "") -> dict:
    raw = (url or "").strip()
    sm = re.match(r"^(https?://)?(www\.)?suno\.com/s/([\w-]{4,64})", raw)
    share = share or (sm.group(3) if sm else "") or next(iter(re.findall(r"[?&]sh=([\w-]{4,64})", raw)), "")
    if share and not re.fullmatch(r"[\w-]{4,64}", share):
        share = ""
    m = SUNO_ID.search(raw)
    shared_sid = await _suno_share_target(share) if share else ""
    sid = m.group(0) if m else shared_sid
    if not sid or ("suno" not in raw.lower() and not SUNO_ID.fullmatch(raw)):
        raise HTTPException(400, "Paste a suno.com song link, like https://suno.com/song/…")
    # A share link is the owner's permission to view that one song, even if it isn't public.
    shared = bool(shared_sid) and shared_sid == sid
    ck = "suno:" + sid + (":" + share if shared else "")
    hit = cache_get(ck)
    if hit:
        return hit
    try:
        r = await client.get(f"https://studio-api.prod.suno.com/api/clip/{sid}", timeout=15)
    except httpx.HTTPError:
        raise HTTPException(502, "Suno didn't answer. Please try again.")
    if r.status_code == 404:
        raise HTTPException(404, "Song not found. Make sure the song is public.")
    if r.status_code != 200:
        raise HTTPException(502, "Could not read this song from Suno. Please try again.")
    d = r.json()
    if d.get("is_trashed") or d.get("status") != "complete":
        raise HTTPException(404, "This song is deleted or not finished yet.")
    if d.get("is_public") is False and not shared:
        raise HTTPException(404, "This song is private. Paste its share link from Suno (Share → Copy link), or make the song public.")
    # Only plain public files. Suno's protected stream (encoded "m4a-opus" media_urls, "/api/forbidden"
    # audio_url) is not a download and is never decoded or worked around.
    audio = d.get("audio_url") or ""
    if not audio.startswith("https://") or "forbidden" in audio:
        audio = next((x.get("url") for x in d.get("media_urls") or []
                      if str(x.get("url", "")).startswith("https://") and not x.get("encoding")
                      and x.get("content_type") in ("mp3", "m4a", "aac", "wav")), "")
    meta = d.get("metadata") or {}
    info = {"id": sid, "title": d.get("title") or "Untitled", "artist": d.get("display_name") or d.get("handle") or "",
            "handle": d.get("handle") or "", "cover": d.get("image_large_url") or d.get("image_url") or "",
            "tags": d.get("display_tags") or meta.get("tags", "")[:200], "duration": meta.get("duration"),
            "model": d.get("major_model_version") or "", "audio": audio, "share": share if shared else ""}
    cache_set(ck, info, 1800)
    return info


@app.get("/studio/suno")
async def studio_suno(url: str):
    info = await _suno_clip(url)
    return {**{k: v for k, v in info.items() if k != "audio"}, "audio": bool(info["audio"])}


_suno_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


@app.get("/studio/suno/file")
async def studio_suno_file(id: str, fmt: str = "mp3", sh: str = ""):
    if fmt not in ("mp3", "wav", "cover") or not SUNO_ID.fullmatch(id or "") or (sh and not re.fullmatch(r"[\w-]{4,64}", sh)):
        raise HTTPException(400, "Bad request.")
    info = await _suno_clip(id, sh)
    name = re.sub(r"[^\w .()-]+", "_", info["title"].encode("ascii", "ignore").decode()).strip()[:80] or "suno-song"
    if fmt == "cover":
        if not info["cover"]:
            raise HTTPException(404, "This song has no cover art.")
        r = await client.get(info["cover"], timeout=20)
        if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/"):
            raise HTTPException(502, "Could not download the cover art.")
        _studio_count("suno-downloader")
        return Response(r.content, media_type=r.headers["content-type"], headers={
            "Content-Disposition": f'attachment; filename="{name} - cover.jpg"', "Cache-Control": "no-store"})
    if not info["audio"]:
        raise HTTPException(404, "Suno doesn't offer a public download for this song. If it's your song, download it from your Suno library.")
    d = STUDIO_DIR / f"suno-{id}"
    out = d / f"song.{fmt}"
    async with _suno_locks[id]:
        if not out.exists():
            d.mkdir(parents=True, exist_ok=True)
            src = d / "source.audio"
            if not src.exists():
                try:
                    async with client.stream("GET", info["audio"], timeout=60) as r:
                        if r.status_code != 200:
                            raise HTTPException(502, "Could not download this song from Suno.")
                        size = 0
                        with src.open("wb") as f:
                            async for chunk in r.aiter_bytes():
                                size += len(chunk)
                                if size > 80 * 1024 * 1024:
                                    raise HTTPException(413, "This song is too large.")
                                f.write(chunk)
                except httpx.HTTPError:
                    src.unlink(missing_ok=True)
                    raise HTTPException(502, "Could not download this song from Suno.")
            codec = ["-c:a", "libmp3lame", "-b:a", "320k", "-id3v2_version", "3", "-metadata", f"title={info['title']}",
                     "-metadata", f"artist={info['artist']}"] if fmt == "mp3" else ["-c:a", "pcm_s16le", "-ar", "44100"]
            tmp = d / f"tmp.{fmt}"
            code, tail = await _run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", *codec, str(tmp)], 300)
            if code != 0:
                print(f"suno {id} convert failed: {tail[-400:]}", flush=True)
                src.unlink(missing_ok=True)
                raise HTTPException(502, "Could not convert this song. Please try again.")
            tmp.rename(out)
    os.utime(d)
    _studio_count("suno-downloader")
    return FileResponse(out, media_type="audio/mpeg" if fmt == "mp3" else "audio/wav", filename=f"{name}.{fmt}")


@app.post("/studio/count")
async def studio_count(body: dict):
    tool = str(body.get("tool", ""))
    if tool not in STUDIO_TOOLS:
        raise HTTPException(400, "Unknown tool.")
    _studio_count(tool)
    return {"ok": True}


# Distribution requests: saved in auth.db, listed in /admin; admins can change the status but never delete.

DIST_STATUSES = ("new", "contacted", "in-progress", "released", "declined")


def _dist_init():
    with _db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS dist_requests (id INTEGER PRIMARY KEY, created REAL NOT NULL, ip TEXT,
            name TEXT NOT NULL, email TEXT NOT NULL, phone TEXT, artist TEXT NOT NULL, title TEXT NOT NULL, release_type TEXT,
            tracks INTEGER, language TEXT, genre TEXT, release_date TEXT, link TEXT, ai_used TEXT, message TEXT,
            status TEXT NOT NULL DEFAULT 'new', note TEXT NOT NULL DEFAULT '')""")


_dist_init()


@app.post("/studio/distribution")
async def studio_distribution(request: Request, body: dict):
    if body.get("website"):  # honeypot
        return {"ok": True}
    name, artist, title = clean(body.get("name"), 80), clean(body.get("artist"), 80), clean(body.get("title"), 120)
    email = clean(body.get("email"), 120).lower()
    if not name or not artist or not title:
        raise HTTPException(400, "Please fill your name, artist name and song title.")
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Please enter a valid email address.")
    if not body.get("rights"):
        raise HTTPException(400, "Please confirm that you own the rights to this music.")
    link = clean(body.get("link"), 2001)
    if len(link) > 2000:
        raise HTTPException(400, "The audio link is too long. Please use a shorter share link.")
    if link and not re.match(r"^https?://", link):
        raise HTTPException(400, "The audio link must start with http:// or https://")
    rtype = body.get("releaseType") if body.get("releaseType") in ("Single", "EP", "Album") else "Single"
    ai = body.get("aiUsed") if body.get("aiUsed") in ("No", "Partly", "Fully") else "No"
    try:
        tracks = max(1, min(50, int(body.get("tracks") or 1)))
    except (TypeError, ValueError):
        tracks = 1
    ip = _client_ip(request)
    with _db() as con:
        recent = con.execute("SELECT COUNT(*) FROM dist_requests WHERE ip = ? AND created > ?", (ip, time.time() - 3600)).fetchone()[0]
        if recent >= 5:
            raise HTTPException(429, "Too many requests from your connection. Please try again later.")
        cur = con.execute("""INSERT INTO dist_requests (created, ip, name, email, phone, artist, title, release_type, tracks, language,
            genre, release_date, link, ai_used, message) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (time.time(), ip, name, email, clean(body.get("phone"), 30), artist, title, rtype, tracks,
                           clean(body.get("language"), 40), clean(body.get("genre"), 40), clean(body.get("releaseDate"), 20),
                           link, ai, clean(body.get("message"), 1500)))
        rid = cur.lastrowid
    _studio_count("music-distribution")
    try:
        esc = html_lib.escape
        await send_mail([{"email": e} for e in sorted(ADMIN_EMAILS)], f"New release request #{rid}: {title} – {artist}",
                        mail_html("New music release request", [f"<b>{esc(title)}</b> by <b>{esc(artist)}</b> ({rtype}, {tracks} track(s))",
                                  f"From: {esc(name)} · {esc(email)} · {esc(clean(body.get('phone'), 30))}",
                                  "Open the admin panel to see the full request."],
                                  (("Open admin panel", f"{SITE_URL}/admin")), footer="tools.bainslamusic.com · Release your music"),
                        reply_to={"email": email}, sender_name="Bainsla Tools")
    except Exception as e:  # noqa: BLE001
        print(f"distribution mail failed: {e!r}", flush=True)
    return {"ok": True, "id": rid}


@app.get("/admin/distribution")
async def admin_distribution(request: Request, page: int = 1):
    require_admin(request)
    page = max(1, page)
    with _db() as con:
        total = con.execute("SELECT COUNT(*) FROM dist_requests").fetchone()[0]
        rows = con.execute("SELECT * FROM dist_requests ORDER BY created DESC LIMIT 50 OFFSET ?", ((page - 1) * 50,)).fetchall()
    keys = ("id", "created", "name", "email", "phone", "artist", "title", "release_type", "tracks", "language", "genre",
            "release_date", "link", "ai_used", "message", "status", "note")
    return {"total": total, "page": page, "items": [{k: r[k] for k in keys} for r in rows]}


@app.post("/admin/distribution/{rid}")
async def admin_distribution_update(request: Request, rid: int, body: dict):
    require_admin(request)
    status = body.get("status")
    if status not in DIST_STATUSES:
        raise HTTPException(400, "Unknown status.")
    with _db() as con:
        cur = con.execute("UPDATE dist_requests SET status = ?, note = ? WHERE id = ?", (status, clean(body.get("note"), 500), rid))
        if not cur.rowcount:
            raise HTTPException(404, "Request not found.")
    return {"ok": True}
