import json
import os
import sqlite3
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

load_dotenv()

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


class MultiplexEnrichPipeline:
    def open_spider(self, spider):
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
                popularity REAL
            )
        """)
        self.db.commit()
        self.trending_ids = self._fetch_weekly_trending_ids()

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

    def process_item(self, item, spider):
        url = item["video_url"]
        if self.db.execute("SELECT 1 FROM media WHERE video_url = ?", (url,)).fetchone():
            return item

        title = item["title"]
        year = item.get("year")
        media_type = item.get("media_type", "movie")
        params = {"query": title}
        if year:
            params["year" if media_type == "movie" else "first_air_date_year"] = year

        results = self._tmdb_get(f"/search/{media_type}", params).get("results", [])
        if not results and media_type == "movie":
            results = self._tmdb_get("/search/tv", {"query": title}).get("results", [])
            if results:
                media_type = "tv"

        overview = poster_url = backdrop_url = trailer_url = runtime = ""
        category = "Drama"
        tmdb_id = None
        popularity = 0.0

        if results:
            hit = results[0]
            tmdb_id = hit.get("id")
            popularity = float(hit.get("popularity", 0.0))
            overview = hit.get("overview", "")
            if hit.get("poster_path"):
                poster_url = f"https://image.tmdb.org/t/p/w500{hit['poster_path']}"
            if hit.get("backdrop_path"):
                backdrop_url = f"https://image.tmdb.org/t/p/w1280{hit['backdrop_path']}"

            details = self._tmdb_get(f"/{media_type}/{tmdb_id}", {"append_to_response": "videos"})
            category = self._normalize_category([g["name"] for g in details.get("genres", [])])
            if media_type == "movie" and details.get("runtime"):
                mins = int(details["runtime"])
                runtime = f"{mins // 60}h {mins % 60}m"
            for vid in details.get("videos", {}).get("results", []):
                if vid.get("site") == "YouTube" and vid.get("type") == "Trailer" and vid.get("key"):
                    trailer_url = f"https://www.youtube.com/watch?v={vid['key']}"
                    break

        slug = f"{title.lower().replace(' ', '_')}_{year or 'na'}"[:48]
        self.db.execute("INSERT OR REPLACE INTO media VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            url, slug, media_type, title, year, category, runtime, overview,
            poster_url, backdrop_url, trailer_url, 1 if trailer_url else 0, tmdb_id, popularity
        ))
        self.db.commit()
        return item

    def close_spider(self, spider):
        rows = self.db.execute("""
            SELECT video_url, id, media_type, title, year, category, runtime,
                   overview, poster_url, backdrop_url, trailer_url, has_trailer,
                   tmdb_id, popularity
            FROM media ORDER BY popularity DESC, title ASC
        """).fetchall()
        self.db.close()

        items, domains = [], set()
        for r in rows:
            domain = urlparse(r[0]).netloc
            if domain:
                domains.add(domain)
            items.append({
                "video_url": r[0], "id": r[1], "media_type": r[2], "title": r[3],
                "year": r[4], "category": r[5], "runtime": r[6], "overview": r[7],
                "poster_url": r[8], "backdrop_url": r[9], "trailer_url": r[10],
                "has_trailer": bool(r[11]), "tmdb_id": r[12], "popularity": r[13],
                "is_trending": False, "trending_rank": 0,
            })

        matched = [i for i in items if i["tmdb_id"] in self.trending_ids]
        others = [i for i in items if i["tmdb_id"] not in self.trending_ids]
        for idx, entry in enumerate((matched + others)[:10], start=1):
            entry["is_trending"] = True
            entry["trending_rank"] = idx

        with open("vrchat_playlist.json", "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, indent=2, ensure_ascii=False)
        with open("allowed_domains.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(sorted(domains)) + "\n")
