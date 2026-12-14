#!/usr/bin/env python3
"""メガ・ウルトラギガ IRIAM配信カレンダー更新スクリプト。

@mega_urtr のポストを15分ごとに確認し、IRIAM配信リンク
(https://web.iriam.app/s/live/...) を含む新しいポストがあったら
data.json に追加して calendar.ics を再生成する。無ければ何もしない。

取得元は無料の FxTwitter API v2 (認証なし)。誤404が多いので
リトライし、ダメなら RSS フィード (FxTwitter / FixupX)、
X公式の埋め込みタイムライン (syndication)、RSSHub、Nitter の
順にフォールバックする。どれか1つ生きていれば動く。
全て失敗した回は警告だけ出して正常終了し、次の実行で再試行する
(カレンダーへの追加はポスト時刻で記録するので、遅れて検知しても
時刻は正確。重複は post_id で防ぐ)。

公開リポジトリの定期実行は60日間リポジトリに動きがないと
自動で無効化されるため、新規ポストが30日以上ない場合は
月1回だけハートビートとして data.json の meta を更新して
コミットを発生させる。
"""
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from zoneinfo import ZoneInfo

USERNAME = "mega_urtr"
DATA_FILE = "data.json"
ICS_FILE = "calendar.ics"
JST = ZoneInfo("Asia/Tokyo")
EVENT_DURATION_MINUTES = 30
HEARTBEAT_DAYS = 30
FETCH_COUNT = 20

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

IRIAM_PATTERN = re.compile(
    r"https://web\.iriam\.app/s/live/[A-Za-z0-9_-]+", re.IGNORECASE
)
TITLE_PATTERN = re.compile("\u3010([^\u3011]+)\u3011")


def atomic_write(path, content):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".tmp_", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.status, res.read()


def normalize_api_post(raw):
    post_id = str(raw.get("id") or "")
    if not post_id:
        return None
    ts = raw.get("created_timestamp")
    if ts:
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    elif raw.get("created_at"):
        dt = parsedate_to_datetime(raw["created_at"])
    else:
        return None
    return {
        "post_id": post_id,
        "datetime": dt.astimezone(JST).isoformat(),
        "text": raw.get("text") or "",
        "url": raw.get("url") or f"https://x.com/{USERNAME}/status/{post_id}",
    }


def fetch_api():
    url = (
        f"https://api.fxtwitter.com/2/profile/{USERNAME}/statuses?"
        + urllib.parse.urlencode({"count": FETCH_COUNT})
    )
    last_error = None
    # 公開インスタンスは誤404を頻繁に返す (2026-12-14 実測)。
    # 間隔を空けて何度か試す。
    for attempt in range(8):
        try:
            status, body = fetch(url)
            data = json.loads(body.decode("utf-8"))
            if data.get("code") != 200:
                raise RuntimeError(f"FxTwitter API code={data.get('code')}")
            posts = [normalize_api_post(p) for p in data.get("results") or []]
            posts = [p for p in posts if p]
            if posts:
                return posts
            raise RuntimeError("API returned no posts")
        except Exception as exc:
            last_error = exc
            if attempt < 7:
                time.sleep(min(3 * (attempt + 1), 20))
    raise RuntimeError(f"FxTwitter API failed: {last_error}")


def strip_html(text):
    return unescape(re.sub(r"<[^>]+>", " ", text or "")).strip()


def parse_rss(xml_bytes):
    root = ET.fromstring(xml_bytes)
    posts = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        match = re.search(r"/status/(\d+)", link) or re.search(
            r"/status/(\d+)", guid
        )
        if not match:
            continue
        pub = (item.findtext("pubDate") or "").strip()
        if not pub:
            continue
        dt = parsedate_to_datetime(pub)
        text = strip_html(item.findtext("description")) or strip_html(
            item.findtext("title")
        )
        posts.append(
            {
                "post_id": match.group(1),
                "datetime": dt.astimezone(JST).isoformat(),
                "text": text,
                "url": f"https://x.com/{USERNAME}/status/{match.group(1)}",
            }
        )
    return posts


# 取得元のフォールバック先 (有名所)。どれか1つ生きていれば動く。
RSS_SOURCES = [
    # FxTwitter / FixupX の RSS フィード
    ("fxtwitter-rss", "https://fxtwitter.com/{user}/feed.xml?count=20"),
    ("fixupx-rss", "https://fixupx.com/{user}/feed.xml?count=20"),
    # RSSHub 公開インスタンス (Twitter ルートが有効な所だけ通る)
    ("rsshub", "https://rsshub.app/twitter/user/{user}"),
    ("rsshub-forever", "https://rsshub.rssforever.com/twitter/user/{user}"),
    # Nitter インスタンス (昔からの定番。生きている所だけ通る)
    ("nitter-poast", "https://nitter.poast.org/{user}/rss"),
    ("nitter-privacydev", "https://nitter.privacydev.net/{user}/rss"),
    ("nitter-tiekoetter", "https://nitter.tiekoetter.com/{user}/rss"),
]


def fetch_rss_source(name, url_template):
    url = url_template.format(user=USERNAME)
    last_error = None
    for attempt in range(2):
        try:
            status, body = fetch(url)
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            posts = parse_rss(body)
            if posts:
                return posts
            raise RuntimeError("RSS parsed but contained no posts")
        except Exception as exc:
            last_error = exc
            if attempt < 1:
                time.sleep(2)
    raise RuntimeError(f"{name} failed: {last_error}")


def parse_syndication(html_bytes):
    text = html_bytes.decode("utf-8", errors="replace")
    match = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        text, re.DOTALL,
    )
    posts = []
    if match:
        try:
            data = json.loads(match.group(1))
            entries = (
                data.get("props", {}).get("pageProps", {})
                .get("timeline", {}).get("entries", [])
            )
            for entry in entries:
                tweet = entry.get("content", {}).get("tweet") or {}
                post_id = str(tweet.get("id_str") or "")
                created = tweet.get("created_at") or ""
                if not post_id or not created:
                    continue
                dt = datetime.strptime(created, "%a %b %d %H:%M:%S %z %Y")
                posts.append({
                    "post_id": post_id,
                    "datetime": dt.astimezone(JST).isoformat(),
                    "text": tweet.get("full_text") or "",
                    "url": f"https://x.com/{USERNAME}/status/{post_id}",
                })
        except (json.JSONDecodeError, ValueError, AttributeError):
            posts = []
    return posts


def fetch_syndication():
    # X 公式の埋め込みタイムライン (認証なし)。
    url = (
        f"https://syndication.twitter.com/srv/timeline-profile/"
        f"screen-name/{USERNAME}"
    )
    last_error = None
    for attempt in range(3):
        try:
            status, body = fetch(url)
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            posts = parse_syndication(body)
            if posts:
                return posts
            raise RuntimeError("syndication parsed but contained no posts")
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(3)
    raise RuntimeError(f"syndication failed: {last_error}")


def fetch_posts():
    try:
        return fetch_api(), "fxtwitter-api"
    except Exception as api_error:
        print(f"::warning::FxTwitter API failed ({api_error}); trying fallbacks")
    errors = []
    for name, template in RSS_SOURCES[:2]:
        try:
            return fetch_rss_source(name, template), name
        except Exception as exc:
            errors.append(str(exc))
    try:
        return fetch_syndication(), "syndication"
    except Exception as exc:
        errors.append(str(exc))
    for name, template in RSS_SOURCES[2:]:
        try:
            return fetch_rss_source(name, template), name
        except Exception as exc:
            errors.append(str(exc))
    raise RuntimeError("all sources failed: " + "; ".join(errors))


def extract_title(text):
    match = TITLE_PATTERN.search(text or "")
    if match:
        return match.group(1).strip()
    for line in (text or "").splitlines():
        cleaned = IRIAM_PATTERN.sub("", line)
        cleaned = re.sub(r"https?://\S+", "", cleaned)
        cleaned = re.sub(r"#\S+", "", cleaned).strip(" 　!！")
        if cleaned:
            return cleaned
    return "メガ・ウルトラギガ IRIAM配信"


def to_record(post):
    iriam = IRIAM_PATTERN.search(post["text"] or "")
    return {
        "post_id": post["post_id"],
        "datetime": post["datetime"],
        "title": extract_title(post["text"]),
        "text": post["text"],
        "url": post["url"],
        "iriam_url": iriam.group(0) if iriam else "",
    }


def escape_ics_text(text):
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def format_ics_datetime(dt):
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def fold_ics_line(line):
    result = []
    current = ""
    for char in line:
        test = current + char
        if len(test.encode("utf-8")) > 75:
            result.append(current)
            current = " " + char
        else:
            current = test
    if current:
        result.append(current)
    return "\r\n".join(result)


def build_calendar(posts):
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Calendar-Mega//IRIAM Calendar//JA",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:メガ・ウルトラギガ IRIAM配信カレンダー",
        "X-WR-TIMEZONE:Asia/Tokyo",
    ]
    for post in posts:
        start = datetime.fromisoformat(post["datetime"])
        end = start + timedelta(minutes=EVENT_DURATION_MINUTES)
        title = post.get("title") or extract_title(post.get("text", ""))
        if not title.startswith("\u3010配信開始\u3011"):
            title = "\u3010配信開始\u3011" + title
        description_parts = [post.get("text", "")]
        if post.get("iriam_url"):
            description_parts.append(post["iriam_url"])
        if post.get("url"):
            description_parts.append(post["url"])
        description = "\n".join(p for p in description_parts if p)
        event = [
            "BEGIN:VEVENT",
            f"UID:{post['post_id']}@calendar-mega",
            f"DTSTAMP:{format_ics_datetime(start)}",
            f"DTSTART:{format_ics_datetime(start)}",
            f"DTEND:{format_ics_datetime(end)}",
            f"SUMMARY:{escape_ics_text(title)}",
            f"DESCRIPTION:{escape_ics_text(description)}",
        ]
        if post.get("iriam_url"):
            event.append(f"URL:{post['iriam_url']}")
        event.append("END:VEVENT")
        lines.extend(fold_ics_line(line) for line in event)
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def load_data():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("posts", [])
    data.setdefault("meta", {})
    return data


def save(data):
    data["posts"].sort(key=lambda p: p["datetime"])
    atomic_write(
        DATA_FILE, json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    )
    atomic_write(ICS_FILE, build_calendar(data["posts"]))


def main():
    data = load_data()
    known_ids = {p["post_id"] for p in data["posts"]}
    now = datetime.now(JST)
    
    try:
        posts, source = fetch_posts()
    except Exception as exc:
        # 取得できない回は警告のみ。15分後の次回に再試行する。
        print(f"::warning::All sources failed: {exc}")
        posts, source = [], "none"
    
    new_records = []
    for post in posts:
        if post["post_id"] in known_ids:
            continue
        if not IRIAM_PATTERN.search(post["text"] or ""):
            continue
        new_records.append(to_record(post))
        known_ids.add(post["post_id"])
    
    if new_records:
        data["posts"].extend(new_records)
        data["meta"]["last_activity"] = now.isoformat()
        data["meta"]["last_source"] = source
        save(data)
        for record in new_records:
            print(f"Added: {record['datetime']} {record['title']}")
        return 0
    
    # 新規なし。定期実行の60日無効化を避けるため、
    # 最後の活動から30日以上経っていたら月1回だけ書き込む。
    last_activity = data["meta"].get("last_activity")
    if last_activity:
        last_dt = datetime.fromisoformat(last_activity)
        if now - last_dt < timedelta(days=HEARTBEAT_DAYS):
            print(f"No new IRIAM posts ({len(posts)} fetched via {source}).")
            return 0
    data["meta"]["last_activity"] = now.isoformat()
    if source != "none":
        data["meta"]["last_source"] = source
    save(data)
    print("Heartbeat: refreshed meta to keep the schedule alive.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
