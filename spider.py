Python 3.13.14 (tags/v3.13.14:fd17997, Jun 10 2026, 13:03:48) [MSC v.1944 64 bit (AMD64)] on win32
Enter "help" below or click "Help" above for more information.
import re
import scrapy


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

    start_urls = [
        "https://commons.wikimedia.org/w/api.php?action=query&generator=categorymembers"
        "&gcmtitle=Category:Public_domain_films&gcmtype=file&gcmlimit=50"
        "&prop=imageinfo&iiprop=url|mime|size&format=json"
    ]

    def parse(self, response):
        data = response.json()
        pages = data.get("query", {}).get("pages", {})

...         for _, page in pages.items():
...             title_raw = page.get("title", "")
...             info_list = page.get("imageinfo", [])
...             if not info_list:
...                 continue
... 
...             info = info_list[0]
...             url = info.get("url", "")
...             mime = info.get("mime", "")
... 
...             if not url.startswith("https://"):
...                 continue
...             if not (mime in ("video/mp4", "video/webm") or url.lower().endswith((".mp4", ".webm"))):
...                 continue
... 
...             clean_title, year = self._extract_title_year(title_raw)
...             yield {
...                 "raw_title": title_raw,
...                 "title": clean_title,
...                 "year": year,
...                 "video_url": url,
...                 "media_type": "movie",
...                 "source": "wikimedia",
...             }
... 
...         cont = data.get("continue", {}).get("gcmcontinue")
...         if cont:
...             yield scrapy.Request(self.start_urls[0] + f"&gcmcontinue={cont}", callback=self.parse)
... 
...     def _extract_title_year(self, filename: str):
...         name = re.sub(r"^File:", "", filename)
...         name = re.sub(r"\.(mp4|webm|ogv)$", "", name, flags=re.IGNORECASE)
...         name = name.replace("_", " ").strip()
...         year_match = re.search(r"\b(18\d{2}|19\d{2}|20\d{2})\b", name)
...         year = int(year_match.group(1)) if year_match else None
...         if year_match:
...             name = name.replace(year_match.group(0), "").strip(" ()-")
