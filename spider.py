import re
import xml.etree.ElementTree as ET
from urllib.parse import quote

import scrapy

from pipelines import (
    evaluate_quest_compatibility,
    extract_quality_tag,
    load_sources_config,
)


class PublicDomainFilmSpider(scrapy.Spider):
    name = "public_domain_films"
    custom_settings = {
        "ROBOTSTXT_OBEY": True,
        "DOWNLOAD_DELAY": 1.0,
        "USER_AGENT": "MultiplexCatalogBot/1.0",
        "ITEM_PIPELINES": {
            "pipelines.MultiplexEnrichPipeline": 300,
        },
    }

    def __init__(self, config_path="sources_config.json", *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.config_path = config_path
        self.sources_config = load_sources_config(self.config_path)
        self.quest_filter = self.sources_config.get("quest_filter", {})
        self._yielded_per_source = {}

    async def start(self):
        sources = [
            s for s in self.sources_config.get("sources", [])
            if s.get("enabled", True) and s.get("url")
        ]
        sources.sort(key=lambda s: int(s.get("priority", 99)))

        for idx, src in enumerate(sources):
            src_id = src.get("id") or f"src_{idx}"
            self._yielded_per_source[src_id] = 0
            src_type = (src.get("type") or "custom_feed").lower()
            meta = {
                "source_id": src_id,
                "source_name": src.get("label") or src.get("name") or "Direct",
                "source_priority": int(src.get("priority", idx + 1)),
                "source_url": src["url"],
                "max_items": src.get("max_items"),
            }
            if src_type == "wikimedia":
                yield scrapy.Request(src["url"], callback=self.parse_wikimedia, meta=meta)
            elif src_type == "internet_archive":
                yield scrapy.Request(src["url"], callback=self.parse_archive_search, meta=meta)
            else:
                yield scrapy.Request(src["url"], callback=self.parse_custom_feed, meta=meta)

    def _source_meta(self, meta: dict) -> dict:
        return {
            "source_id": meta["source_id"],
            "source_name": meta["source_name"],
            "source_priority": meta["source_priority"],
            "source_url": meta["source_url"],
            "max_items": meta.get("max_items"),
        }

    def _can_emit(self, source_id: str, max_items) -> bool:
        if max_items is None:
            return True
        return self._yielded_per_source.get(source_id, 0) < int(max_items)

    def _mark_emitted(self, source_id: str):
        self._yielded_per_source[source_id] = self._yielded_per_source.get(source_id, 0) + 1

    # ---------------- Wikimedia Commons ----------------

    def parse_wikimedia(self, response):
        meta = response.meta
        source_id = meta["source_id"]
        max_items = meta.get("max_items")

        data = response.json()
        pages = data.get("query", {}).get("pages", {})

        for _, page in pages.items():
            if not self._can_emit(source_id, max_items):
                return

            title_raw = page.get("title", "")
            info_list = page.get("imageinfo", [])
            if not info_list:
                continue

            info = info_list[0]
            url = info.get("url", "")
            mime = info.get("mime", "")
            size_bytes = info.get("size")
            file_size_mb = round(size_bytes / (1024 * 1024), 2) if size_bytes else None
            quality_tag = extract_quality_tag(title_raw + " " + url, height=info.get("height"))

            ok, _ = evaluate_quest_compatibility(
                url=url,
                quest_filter=self.quest_filter,
                mime=mime,
                quality_tag=quality_tag,
                file_size_mb=file_size_mb,
            )
            if not ok:
                continue

            clean_title, year = self._extract_title_year(title_raw)
            self._mark_emitted(source_id)
            yield {
                "raw_title": title_raw,
                "title": clean_title,
                "year": year,
                "video_url": url,
                "media_type": "movie",
                "source": "wikimedia",
                "source_name": meta["source_name"],
                "source_priority": meta["source_priority"],
                "quality_tag": quality_tag,
                "mime": mime,
                "file_size_mb": file_size_mb,
                "duration_minutes": None,
                "codec_hint": "",
            }

        cont = data.get("continue", {}).get("gcmcontinue")
        if cont and self._can_emit(source_id, max_items):
            next_url = meta["source_url"] + f"&gcmcontinue={cont}"
            yield scrapy.Request(next_url, callback=self.parse_wikimedia, meta=self._source_meta(meta))

    # ---------------- Internet Archive ----------------

    def parse_archive_search(self, response):
        meta = response.meta
        source_id = meta["source_id"]
        max_items = meta.get("max_items")

        data = response.json()
        docs = data.get("response", {}).get("docs", [])
        for doc in docs:
            if not self._can_emit(source_id, max_items):
                break
            identifier = doc.get("identifier")
            if not identifier:
                continue
            item_meta = self._source_meta(meta)
            item_meta["ia_identifier"] = identifier
            item_meta["ia_title"] = doc.get("title", identifier)
            item_meta["ia_year"] = doc.get("year")
            yield scrapy.Request(
                f"https://archive.org/metadata/{quote(identifier)}",
                callback=self.parse_archive_metadata,
                meta=item_meta,
            )

    def parse_archive_metadata(self, response):
        meta = response.meta
        source_id = meta["source_id"]
        if not self._can_emit(source_id, meta.get("max_items")):
            return

        data = response.json()
        identifier = meta["ia_identifier"]
        files = data.get("files", [])
        md = data.get("metadata", {})

        raw_title = md.get("title") or meta.get("ia_title") or identifier
        if isinstance(raw_title, list):
            raw_title = raw_title[0] if raw_title else identifier
        raw_year = md.get("year") or meta.get("ia_year")
        if isinstance(raw_year, list):
            raw_year = raw_year[0] if raw_year else None
        clean_title, extracted_year = self._extract_title_year(str(raw_title))
        year = self._parse_year(raw_year) or extracted_year

        candidates = []
        for f in files:
            fname = f.get("name", "")
            if not fname:
                continue
            fmt = str(f.get("format", ""))
            url = f"https://archive.org/download/{quote(identifier)}/{quote(fname)}"
            size_mb = self._parse_bytes_to_mb(f.get("size"))
            dur_min = self._parse_duration_minutes(f.get("length"))
            quality_tag = extract_quality_tag(f"{fname} {fmt}", height=f.get("height"))

            ok, score = evaluate_quest_compatibility(
                url=url,
                quest_filter=self.quest_filter,
                mime="video/mp4" if fname.lower().endswith(".mp4") else "",
                codec_hint=fmt,
                quality_tag=quality_tag,
                file_size_mb=size_mb,
                duration_minutes=dur_min,
            )
            if not ok:
                continue

            # Boost Archive.org's standard h.264 / MPEG4 derivatives
            if "h.264" in fmt.lower() or "mpeg4" in fmt.lower():
                score += 15
            candidates.append((score, url, quality_tag, fmt, size_mb, dur_min))

        if not candidates:
            return

        candidates.sort(key=lambda c: (-c[0], c[1]))
        _, best_url, quality_tag, codec_hint, size_mb, dur_min = candidates[0]

        self._mark_emitted(source_id)
        yield {
            "raw_title": str(raw_title),
            "title": clean_title,
            "year": year,
            "video_url": best_url,
            "media_type": "movie",
            "source": "internet_archive",
            "source_name": meta["source_name"],
            "source_priority": meta["source_priority"],
            "quality_tag": quality_tag,
            "mime": "video/mp4" if best_url.lower().endswith(".mp4") else "",
            "file_size_mb": size_mb,
            "duration_minutes": dur_min,
            "codec_hint": codec_hint,
        }

    # ---------------- Custom JSON / RSS / Atom Feed ----------------

    def parse_custom_feed(self, response):
        meta = response.meta
        text = response.text.lstrip()
        if text.startswith("{") or text.startswith("["):
            yield from self._parse_custom_json(response, meta)
        else:
            yield from self._parse_custom_rss(response, meta)

    def _parse_custom_json(self, response, meta):
        source_id = meta["source_id"]
        max_items = meta.get("max_items")
        payload = response.json()
        entries = payload.get("items", []) if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            return

        for entry in entries:
            if not self._can_emit(source_id, max_items):
                return
            if not isinstance(entry, dict):
                continue
            url = entry.get("video_url") or entry.get("url") or entry.get("stream_url") or ""
            title_raw = entry.get("title") or entry.get("name") or ""
            if not url or not title_raw:
                continue

            clean_title, extracted_year = self._extract_title_year(str(title_raw))
            year = self._parse_year(entry.get("year")) or extracted_year
            quality_tag = entry.get("quality") or entry.get("resolution") or extract_quality_tag(f"{title_raw} {url}")
            size_mb = entry.get("file_size_mb") or entry.get("size_mb")
            dur_min = entry.get("duration_minutes")
            codec_hint = str(entry.get("codec") or entry.get("format") or "")

            ok, _ = evaluate_quest_compatibility(
                url=url,
                quest_filter=self.quest_filter,
                mime=str(entry.get("mime") or ""),
                codec_hint=codec_hint,
                quality_tag=quality_tag,
                file_size_mb=size_mb,
                duration_minutes=dur_min,
            )
            if not ok:
                continue

            self._mark_emitted(source_id)
            yield {
                "raw_title": str(title_raw),
                "title": clean_title,
                "year": year,
                "video_url": url,
                "media_type": entry.get("media_type", "movie"),
                "source": "custom_feed",
                "source_name": meta["source_name"],
                "source_priority": meta["source_priority"],
                "quality_tag": quality_tag,
                "mime": str(entry.get("mime") or ""),
                "file_size_mb": size_mb,
                "duration_minutes": dur_min,
                "codec_hint": codec_hint,
            }

    def _parse_custom_rss(self, response, meta):
        source_id = meta["source_id"]
        max_items = meta.get("max_items")
        try:
            root = ET.fromstring(response.body)
        except ET.ParseError:
            return

        nodes = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
        for node in nodes:
            if not self._can_emit(source_id, max_items):
                return

            title_el = node.find("title")
            if title_el is None:
                title_el = node.find("{http://www.w3.org/2005/Atom}title")
            title_raw = (title_el.text or "").strip() if title_el is not None else ""

            url = ""
            mime = ""
            size_mb = None
            enclosure = node.find("enclosure")
            if enclosure is not None and enclosure.attrib.get("url"):
                url = enclosure.attrib["url"]
                mime = enclosure.attrib.get("type", "")
                size_mb = self._parse_bytes_to_mb(enclosure.attrib.get("length"))
            else:
                for child in node:
                    if child.tag.endswith("content") and child.attrib.get("url"):
                        url = child.attrib["url"]
                        mime = child.attrib.get("type", "")
                        break
                if not url:
                    link_el = node.find("link")
                    if link_el is not None:
                        url = (link_el.attrib.get("href") or link_el.text or "").strip()

            if not url or not title_raw:
                continue

            clean_title, year = self._extract_title_year(title_raw)
            quality_tag = extract_quality_tag(f"{title_raw} {url}")
            ok, _ = evaluate_quest_compatibility(
                url=url,
                quest_filter=self.quest_filter,
                mime=mime,
                quality_tag=quality_tag,
                file_size_mb=size_mb,
            )
            if not ok:
                continue

            self._mark_emitted(source_id)
            yield {
                "raw_title": title_raw,
                "title": clean_title,
                "year": year,
                "video_url": url,
                "media_type": "movie",
                "source": "custom_feed",
                "source_name": meta["source_name"],
                "source_priority": meta["source_priority"],
                "quality_tag": quality_tag,
                "mime": mime,
                "file_size_mb": size_mb,
                "duration_minutes": None,
                "codec_hint": "",
            }

    # ---------------- Helpers ----------------

    def _extract_title_year(self, filename: str):
        name = re.sub(r"^File:", "", filename or "")
        name = re.sub(r"\.(mp4|webm|ogv|mkv|avi|wmv)$", "", name, flags=re.IGNORECASE)
        name = name.replace("_", " ").strip()
        year_match = re.search(r"\b(18\d{2}|19\d{2}|20\d{2})\b", name)
        year = int(year_match.group(1)) if year_match else None
        if year_match:
            name = name.replace(year_match.group(0), "").strip(" ()-")
        return name, year

    def _parse_year(self, val):
        if val is None:
            return None
        m = re.search(r"\b(18\d{2}|19\d{2}|20\d{2})\b", str(val))
        return int(m.group(1)) if m else None

    def _parse_bytes_to_mb(self, val):
        if val is None or val == "":
            return None
        try:
            return round(float(val) / (1024.0 * 1024.0), 2)
        except (ValueError, TypeError):
            return None

    def _parse_duration_minutes(self, val):
        if val is None or val == "":
            return None
        s = str(val).strip()
        if ":" in s:
            parts = s.split(":")
            try:
                nums = [float(p) for p in parts]
                if len(nums) == 3:
                    return round(nums[0] * 60.0 + nums[1] + nums[2] / 60.0, 2)
                if len(nums) == 2:
                    return round(nums[0] + nums[1] / 60.0, 2)
            except ValueError:
                return None
        try:
            return round(float(s) / 60.0, 2)
        except ValueError:
            return None
