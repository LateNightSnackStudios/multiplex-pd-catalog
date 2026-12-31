import copy
import json
import os
import re
import sqlite3
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

load_dotenv()

DEFAULT_SOURCES_CONFIG = {
    "version": 1,
    "sources": [
        {
            "id": "archive_org_pd",
            "label": "Archive.org",
            "name": "Internet Archive Public Domain Movies",
            "type": "internet_archive",
            "url": (
                "https://archive.org/advancedsearch.php?q=collection%3Afeature_films+AND+mediatype%3Amovies"
                "&fl%5B%5D=identifier&fl%5B%5D=title&fl%5B%5D=year&fl%5B%5D=downloads"
                "&sort%5B%5D=downloads+desc&rows=50&page=1&output=json"
            ),
            "priority": 1,
            "enabled": True,
            "max_items": 50,
        },
        {
            "id": "wikimedia_pd",
            "label": "Wikimedia",
            "name": "Wikimedia Commons Public Domain Films",
            "type": "wikimedia",
            "url": (
                "https://commons.wikimedia.org/w/api.php?action=query&generator=categorymembers"
                "&gcmtitle=Category:Public_domain_films&gcmtype=file&gcmlimit=50"
                "&prop=imageinfo&iiprop=url|mime|size&format=json"
            ),
            "priority": 2,
            "enabled": True,
            "max_items": 100,
        },
    ],
    "quest_filter": {
        "require_direct_mp4": True,
        "exclude_incompatible_codecs": True,
        "prefer_web_h264_aac": True,
        "max_file_size_mb": None,
        "max_duration_minutes": None,
    },
    "grouping": {
        "enabled": True,
        "match_by": "tmdb_id_then_title_year",
        "max_sources_per_movie": 5,
    },
}

INCOMPATIBLE_CONTAINER_EXTS = (".mkv", ".avi", ".wmv", ".ogv", ".flv", ".mov", ".m2ts")
INCOMPATIBLE_CODEC_RE = re.compile(r"(?:^|[\W_])(av1|av01|hevc|h\.?265|x265|vp9)(?:$|[\W_])", re.IGNORECASE)
QUALITY_RE = re.compile(r"\b(2160p|1080p|720p|540p|480p|360p)\b", re.IGNORECASE)
H264_HINT_RE = re.compile(r"(h\.?264|x264|avc|aac|mpeg4|web|faststart)", re.IGNORECASE)

CATEGORY_MAP = {
    "Action": "Action & Adventure",
    "Adventure": "Action & Adventure",
    "Western": "Action & Adventure",
    "War": "Action & Adventure",
    "Thriller": "Action & Adventure",
    "Crime": "Action & Adventure",
    "Action & Adventure": "Action & Adventure",
    "Comedy": "Comedy",
    "Drama": "Drama",
    "Romance": "Drama",
    "Horror": "Horror & Sci-Fi",
    "Science Fiction": "Horror & Sci-Fi",
    "Sci-Fi & Fantasy": "Horror & Sci-Fi",
    "Mystery": "Horror & Sci-Fi",
    "Fantasy": "Horror & Sci-Fi",
    "Animation": "Animation & Family",
    "Family": "Animation & Family",
    "Kids": "Animation & Family",
    "Documentary": "Documentary",
    "History": "Documentary",
}


def load_sources_config(path: str = "sources_config.json") -> dict:
    """Load sources_config.json if present, merged over DEFAULT_SOURCES_CONFIG."""
    cfg = copy.deepcopy(DEFAULT_SOURCES_CONFIG)
    candidates = [path, os.path.join(os.path.dirname(os.path.abspath(__file__)), path)]
    for candidate in candidates:
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    user_cfg = json.load(f)
                if isinstance(user_cfg.get("sources"), list):
                    cfg["sources"] = user_cfg["sources"]
                if isinstance(user_cfg.get("quest_filter"), dict):
                    cfg["quest_filter"].update(user_cfg["quest_filter"])
                if isinstance(user_cfg.get("grouping"), dict):
                    cfg["grouping"].update(user_cfg["grouping"])
                return cfg
            except Exception:
                return cfg
    return cfg


def normalize_title(title: str) -> str:
    """Normalize movie title for fallback deduplication."""
    t = (title or "").lower().strip()
    t = re.sub(r"^(the|a|an)\s+", "", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def extract_quality_tag(text: str, height=None) -> str:
    """Infer a short quality label like '720p' or '1080p'."""
    if height:
        try:
            h = int(float(height))
            if h >= 1000:
                return "1080p"
            if h >= 680:
                return "720p"
            if h >= 440:
                return "480p"
            if h > 0:
                return f"{h}p"
        except (ValueError, TypeError):
            pass
    m = QUALITY_RE.search(text or "")
    return m.group(1).lower() if m else ""


def evaluate_quest_compatibility(
    url: str,
    quest_filter: dict,
    mime: str = "",
    codec_hint: str = "",
    quality_tag: str = "",
    file_size_mb=None,
    duration_minutes=None,
):
    """Return (is_allowed, quest_score) based on quest_filter config."""
    if not url or not url.startswith("https://"):
        return False, -1

    parsed_path = urlparse(url).path.lower()
    combined_text = f"{parsed_path} {mime} {codec_hint} {quality_tag}".lower()

    if quest_filter.get("exclude_incompatible_codecs", True):
        if parsed_path.endswith(INCOMPATIBLE_CONTAINER_EXTS):
            return False, -1
        if INCOMPATIBLE_CODEC_RE.search(combined_text):
            return False, -1

    if quest_filter.get("require_direct_mp4", True):
        is_mp4 = parsed_path.endswith(".mp4") or (mime.lower() == "video/mp4")
        if not is_mp4:
            return False, -1

    max_size = quest_filter.get("max_file_size_mb")
    if max_size is not None and file_size_mb is not None:
        try:
            if float(file_size_mb) > float(max_size):
                return False, -1
        except (ValueError, TypeError):
            pass

    max_dur = quest_filter.get("max_duration_minutes")
    if max_dur is not None and duration_minutes is not None:
        try:
            if float(duration_minutes) > float(max_dur):
                return False, -1
        except (ValueError, TypeError):
            pass

    score = 0
    if parsed_path.endswith(".mp4") or mime.lower() == "video/mp4":
        score += 30
    if quest_filter.get("prefer_web_h264_aac", True):
        if H264_HINT_RE.search(combined_text):
            score += 25
        q = (quality_tag or "").lower()
        if q == "1080p":
            score += 22
        elif q == "720p":
            score += 25  # Sweet spot for Quest & VRChat bandwidth
        elif q == "480p":
            score += 12
        elif q == "2160p":
            score += 5
    return True, score


class MultiplexEnrichPipeline:
    def __init__(self, crawler=None):
        self.crawler = crawler

    @classmethod
    def from_crawler(cls, crawler):
        return cls(crawler=crawler)

    def open_spider(self):
        spider = self.crawler.spider if self.crawler else None
        config_path = getattr(spider, "config_path", "sources_config.json") if spider else "sources_config.json"
        self.config = load_sources_config(config_path)
        self.quest_filter = self.config.get("quest_filter", {})
        self.grouping = self.config.get("grouping", {})
        self.tmdb_token = os.getenv("TMDB_API_TOKEN", "").strip()
        self.is_v3 = len(self.tmdb_token) <= 40 and "." not in self.tmdb_token
        self.session = requests.Session()
        if self.tmdb_token and not self.is_v3:
            self.session.headers.update({"Authorization": f"Bearer {self.tmdb_token}"})

        self.db = sqlite3.connect("catalog.db")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS media (
                video_url TEXT PRIMARY KEY,
                id TEXT,
                media_type TEXT,
                title TEXT,
                year INTEGER,
                category TEXT,
                runtime TEXT,
                overview TEXT,
                poster_url TEXT,
                backdrop_url TEXT,
                trailer_url TEXT,
                has_trailer INTEGER,
                tmdb_id INTEGER,
                popularity REAL,
                source_name TEXT DEFAULT '',
                source_priority INTEGER DEFAULT 99,
                quality_tag TEXT DEFAULT '',
                quest_score INTEGER DEFAULT 0,
                file_size_mb REAL,
                duration_minutes REAL,
                codec_hint TEXT DEFAULT ''
            )
        """)
        self._ensure_columns()
        self.db.commit()
        self.tmdb_cache = {}
        self.trending_ids = self._fetch_weekly_trending_ids()

    def _ensure_columns(self):
        existing = {row[1] for row in self.db.execute("PRAGMA table_info(media)").fetchall()}
        additions = {
            "source_name": "TEXT DEFAULT ''",
            "source_priority": "INTEGER DEFAULT 99",
            "quality_tag": "TEXT DEFAULT ''",
            "quest_score": "INTEGER DEFAULT 0",
            "file_size_mb": "REAL",
            "duration_minutes": "REAL",
            "codec_hint": "TEXT DEFAULT ''",
        }
        for col, col_def in additions.items():
            if col not in existing:
                self.db.execute(f"ALTER TABLE media ADD COLUMN {col} {col_def}")

    def _tmdb_get(self, path, params=None):
        if not self.tmdb_token:
            return {}
        params = dict(params or {})
        if self.is_v3:
            params["api_key"] = self.tmdb_token
        try:
            r = self.session.get(f"https://api.themoviedb.org/3{path}", params=params, timeout=10)
            return r.json() if r.ok else {}
        except Exception:
            return {}

    def _fetch_weekly_trending_ids(self):
        ids = set()
        for kind in ("movie", "tv"):
            data = self._tmdb_get(f"/trending/{kind}/week")
            for entry in data.get("results", []):
                if "id" in entry:
                    ids.add(entry["id"])
        return ids

    def _normalize_category(self, raw_genres):
        for g in raw_genres:
            if g in CATEGORY_MAP:
                return CATEGORY_MAP[g]
        return "Drama"

    def _enrich_metadata(self, title: str, year, media_type: str):
        cache_key = (normalize_title(title), year, media_type)
        if cache_key in self.tmdb_cache:
            return self.tmdb_cache[cache_key]

        params = {"query": title}
        if year:
            params["year" if media_type == "movie" else "first_air_date_year"] = year

        results = self._tmdb_get(f"/search/{media_type}", params).get("results", [])
        if not results and media_type == "movie":
            results = self._tmdb_get("/search/tv", {"query": title}).get("results", [])
            if results:
                media_type = "tv"

        meta = {
            "media_type": media_type,
            "title": title,
            "year": year,
            "overview": "",
            "poster_url": "",
            "backdrop_url": "",
            "trailer_url": "",
            "runtime": "",
            "category": "Drama",
            "tmdb_id": None,
            "popularity": 0.0,
        }

        if results:
            hit = results[0]
            tmdb_id = hit.get("id")
            meta["tmdb_id"] = tmdb_id
            meta["popularity"] = float(hit.get("popularity", 0.0))
            meta["overview"] = hit.get("overview", "") or ""
            canonical = hit.get("title") or hit.get("name")
            if canonical:
                meta["title"] = canonical
            if not meta["year"]:
                rel = hit.get("release_date") or hit.get("first_air_date") or ""
                if len(rel) >= 4 and rel[:4].isdigit():
                    meta["year"] = int(rel[:4])
            if hit.get("poster_path"):
                meta["poster_url"] = f"https://image.tmdb.org/t/p/w500{hit['poster_path']}"
            if hit.get("backdrop_path"):
                meta["backdrop_url"] = f"https://image.tmdb.org/t/p/w1280{hit['backdrop_path']}"

            details = self._tmdb_get(f"/{media_type}/{tmdb_id}", {"append_to_response": "videos"})
            meta["category"] = self._normalize_category([g["name"] for g in details.get("genres", [])])
            if media_type == "movie" and details.get("runtime"):
                mins = int(details["runtime"])
                meta["runtime"] = f"{mins // 60}h {mins % 60}m"
            for vid in details.get("videos", {}).get("results", []):
                if vid.get("site") == "YouTube" and vid.get("type") == "Trailer" and vid.get("key"):
                    meta["trailer_url"] = f"https://www.youtube.com/watch?v={vid['key']}"
                    break

        self.tmdb_cache[cache_key] = meta
        return meta

    def process_item(self, item):
        url = item["video_url"]
        source_name = item.get("source_name") or item.get("source") or "Source"
        source_priority = int(item.get("source_priority", 99))
        quality_tag = item.get("quality_tag") or extract_quality_tag(url)
        codec_hint = item.get("codec_hint", "")
        mime = item.get("mime", "")
        file_size_mb = item.get("file_size_mb")
        duration_minutes = item.get("duration_minutes")

        ok, quest_score = evaluate_quest_compatibility(
            url=url,
            quest_filter=self.quest_filter,
            mime=mime,
            codec_hint=codec_hint,
            quality_tag=quality_tag,
            file_size_mb=file_size_mb,
            duration_minutes=duration_minutes,
        )
        if not ok:
            return item

        existing = self.db.execute("SELECT 1 FROM media WHERE video_url = ?", (url,)).fetchone()
        if existing:
            self.db.execute(
                """
                UPDATE media
                SET source_name = ?, source_priority = ?, quality_tag = ?, quest_score = ?,
                    file_size_mb = COALESCE(?, file_size_mb),
                    duration_minutes = COALESCE(?, duration_minutes),
                    codec_hint = CASE WHEN ? != '' THEN ? ELSE codec_hint END
                WHERE video_url = ?
                """,
                (
                    source_name,
                    source_priority,
                    quality_tag,
                    quest_score,
                    file_size_mb,
                    duration_minutes,
                    codec_hint,
                    codec_hint,
                    url,
                ),
            )
            self.db.commit()
            return item

        title = item["title"]
        year = item.get("year")
        media_type = item.get("media_type", "movie")
        meta = self._enrich_metadata(title, year, media_type)

        slug = re.sub(r"[^a-z0-9_]+", "_", f"{meta['title'].lower()}_{meta['year'] or 'na'}").strip("_")[:48]
        self.db.execute(
            """
            INSERT OR REPLACE INTO media (
                video_url, id, media_type, title, year, category, runtime, overview,
                poster_url, backdrop_url, trailer_url, has_trailer, tmdb_id, popularity,
                source_name, source_priority, quality_tag, quest_score,
                file_size_mb, duration_minutes, codec_hint
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                url,
                slug,
                meta["media_type"],
                meta["title"],
                meta["year"],
                meta["category"],
                meta["runtime"],
                meta["overview"],
                meta["poster_url"],
                meta["backdrop_url"],
                meta["trailer_url"],
                1 if meta["trailer_url"] else 0,
                meta["tmdb_id"],
                meta["popularity"],
                source_name,
                source_priority,
                quality_tag,
                quest_score,
                file_size_mb,
                duration_minutes,
                codec_hint,
            ),
        )
        self.db.commit()
        return item

    def _source_label(self, index: int, source_name: str, quality_tag: str) -> str:
        clean_name = source_name or "Direct"
        suffix = f" ({quality_tag})" if quality_tag else ""
        return f"Source {index} · {clean_name}{suffix}"

    def close_spider(self):
        rows = self.db.execute("""
            SELECT video_url, id, media_type, title, year, category, runtime,
                   overview, poster_url, backdrop_url, trailer_url, has_trailer,
                   tmdb_id, popularity, source_name, source_priority, quality_tag,
                   quest_score, file_size_mb, duration_minutes, codec_hint
            FROM media
            ORDER BY popularity DESC, title ASC
        """).fetchall()
        self.db.close()

        # Build priority map from currently enabled sources in sources_config.json
        enabled_sources = [s for s in self.config.get("sources", []) if s.get("enabled", True)]
        priority_by_label = {
            (s.get("label") or "").lower(): int(s.get("priority", idx + 1))
            for idx, s in enumerate(enabled_sources)
        }
        disabled_labels = {
            (s.get("label") or "").lower()
            for s in self.config.get("sources", [])
            if not s.get("enabled", True)
        }

        filtered_rows = []
        for r in rows:
            url = r[0]
            src_name = r[14] or ("Wikimedia" if "wikimedia.org" in url else "Archive.org" if "archive.org" in url else "Direct")
            if src_name.lower() in disabled_labels:
                continue

            src_priority = priority_by_label.get(src_name.lower(), int(r[15] if r[15] is not None else 99))
            quality_tag = r[16] or extract_quality_tag(url)
            codec_hint = r[20] or ""
            ok, quest_score = evaluate_quest_compatibility(
                url=url,
                quest_filter=self.quest_filter,
                codec_hint=codec_hint,
                quality_tag=quality_tag,
                file_size_mb=r[18],
                duration_minutes=r[19],
            )
            if not ok:
                continue

            filtered_rows.append({
                "video_url": url,
                "id": r[1],
                "media_type": r[2],
                "title": r[3],
                "year": r[4],
                "category": r[5],
                "runtime": r[6],
                "overview": r[7],
                "poster_url": r[8],
                "backdrop_url": r[9],
                "trailer_url": r[10],
                "has_trailer": bool(r[11]),
                "tmdb_id": r[12],
                "popularity": float(r[13] or 0.0),
                "source_name": src_name,
                "source_priority": src_priority,
                "quality_tag": quality_tag,
                "quest_score": max(int(r[17] or 0), quest_score),
            })

        group_enabled = bool(self.grouping.get("enabled", True))
        match_by = self.grouping.get("match_by", "tmdb_id_then_title_year")
        max_sources = max(1, int(self.grouping.get("max_sources_per_movie", 5)))

        grouped = {}
        group_order = []

        for idx, row in enumerate(filtered_rows):
            if not group_enabled:
                key = f"single:{idx}:{row['video_url']}"
            elif match_by != "title_year_only" and row["tmdb_id"] is not None:
                key = f"tmdb:{row['tmdb_id']}"
            else:
                key = f"title:{normalize_title(row['title'])}:{row['year'] or ''}"

            if key not in grouped:
                grouped[key] = []
                group_order.append(key)
            grouped[key].append(row)

        items = []
        domains = set()

        # Include configured domains of enabled sources
        for s in enabled_sources:
            dom = urlparse(s.get("url", "")).netloc
            if dom:
                domains.add(dom)

        for key in group_order:
            candidates = grouped[key]
            # Sort by configured priority first, then Quest/H.264 quality score descending
            candidates.sort(key=lambda c: (c["source_priority"], -c["quest_score"], c["video_url"]))

            # Deduplicate URLs within the movie group and cap at max_sources
            seen_urls = set()
            unique_candidates = []
            for c in candidates:
                if c["video_url"] in seen_urls:
                    continue
                seen_urls.add(c["video_url"])
                unique_candidates.append(c)
                if len(unique_candidates) >= max_sources:
                    break

            sources_list = []
            for s_idx, c in enumerate(unique_candidates, start=1):
                dom = urlparse(c["video_url"]).netloc
                if dom:
                    domains.add(dom)
                sources_list.append({
                    "label": self._source_label(s_idx, c["source_name"], c["quality_tag"]),
                    "url": c["video_url"],
                    "source_name": c["source_name"],
                    "quality": c["quality_tag"],
                    "priority": c["source_priority"],
                })

            # Pick the richest metadata across merged rows
            best = max(
                candidates,
                key=lambda c: (
                    1 if c["tmdb_id"] is not None else 0,
                    1 if c["poster_url"] else 0,
                    1 if c["overview"] else 0,
                    c["popularity"],
                ),
            )
            poster_url = best["poster_url"] or next((c["poster_url"] for c in candidates if c["poster_url"]), "")
            backdrop_url = best["backdrop_url"] or next((c["backdrop_url"] for c in candidates if c["backdrop_url"]), "")
            trailer_url = best["trailer_url"] or next((c["trailer_url"] for c in candidates if c["trailer_url"]), "")
            overview = best["overview"] or next((c["overview"] for c in candidates if c["overview"]), "")
            runtime = best["runtime"] or next((c["runtime"] for c in candidates if c["runtime"]), "")

            items.append({
                "video_url": sources_list[0]["url"],
                "sources": sources_list,
                "id": best["id"],
                "media_type": best["media_type"],
                "title": best["title"],
                "year": best["year"],
                "category": best["category"],
                "runtime": runtime,
                "overview": overview,
                "poster_url": poster_url,
                "backdrop_url": backdrop_url,
                "trailer_url": trailer_url,
                "has_trailer": bool(trailer_url),
                "tmdb_id": best["tmdb_id"],
                "popularity": max(c["popularity"] for c in candidates),
                "is_trending": False,
                "trending_rank": 0,
            })

        items.sort(key=lambda x: (-x["popularity"], (x["title"] or "").lower()))

        matched = [i for i in items if i["tmdb_id"] in self.trending_ids]
        others = [i for i in items if i["tmdb_id"] not in self.trending_ids]
        for idx, entry in enumerate((matched + others)[:10], start=1):
            entry["is_trending"] = True
            entry["trending_rank"] = idx

        with open("vrchat_playlist.json", "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, indent=2, ensure_ascii=False)
        with open("allowed_domains.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(sorted(domains)) + "\n")
