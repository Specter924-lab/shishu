from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from urllib.parse import urlparse, parse_qs, unquote

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="拾书")
app.mount("/static", StaticFiles(directory="static"), name="static")

TIMEOUT = 7
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Shishu/1.1)",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5"
}
PAN_HOSTS = (
    "pan.baidu.com", "aliyundrive.com", "alipan.com", "pan.quark.cn",
    "cloud.189.cn", "123pan.com", "pan.xunlei.com", "drive.google.com",
    "1drv.ms", "onedrive.live.com"
)

class SearchRequest(BaseModel):
    query: str
    category: str = "all"
    platform: str = "all"

def make_result(source, title, url, description="", authors=None):
    return {"source": source, "title": title or "未提供标题",
            "url": url or "", "description": description or "",
            "authors": authors or []}

def get_json(url, params=None):
    response = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()

def search_google_books(q):
    data = get_json("https://www.googleapis.com/books/v1/volumes",
                    {"q": f'intitle:{q}', "maxResults": 12})
    out = []
    for item in data.get("items", []):
        info = item.get("volumeInfo", {})
        out.append(make_result("Google Books", info.get("title"),
            info.get("previewLink") or info.get("infoLink"),
            info.get("description", ""), info.get("authors", [])))
    return out

def search_open_library(q):
    data = get_json("https://openlibrary.org/search.json", {"q": q, "limit": 12})
    out = []
    for item in data.get("docs", []):
        key = item.get("key", "")
        out.append(make_result("Open Library", item.get("title"),
            "https://openlibrary.org" + key if key else "",
            "", item.get("author_name", [])))
    return out

def search_gutenberg(q):
    data = get_json("https://gutendex.com/books/", {"search": q})
    return [make_result("Gutenberg", item.get("title"),
            "https://www.gutenberg.org/ebooks/" + str(item.get("id")),
            "公版电子书目录及下载入口",
            [author.get("name", "") for author in item.get("authors", [])])
            for item in data.get("results", [])[:12]]

class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items, self.active, self.in_h2 = [], None, False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "")
        if tag == "h2":
            self.in_h2 = True
        if tag == "a" and ("result__a" in classes or "b_title" in classes
                           or "result-link" in classes or self.in_h2):
            self.active = {"title": "", "url": attrs.get("href", "")}

    def handle_data(self, data):
        if self.active is not None:
            self.active["title"] += data

    def handle_endtag(self, tag):
        if tag == "a" and self.active is not None:
            if self.active["title"].strip() and self.active["url"]:
                self.items.append(self.active)
            self.active = None
        if tag == "h2":
            self.in_h2 = False

def unwrap_url(url):
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlparse(url)
    if "duckduckgo.com" in parsed.netloc:
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        if target:
            return unquote(target)
    return url

def search_engine(engine, query):
    if engine == "DuckDuckGo":
        response = requests.post("https://html.duckduckgo.com/html/",
            data={"q": query}, headers=HEADERS, timeout=TIMEOUT)
    else:
        response = requests.get("https://www.bing.com/search",
            params={"q": query, "count": 8}, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    parser = LinkParser()
    parser.feed(response.text)
    return [(engine, row["title"].strip(), unwrap_url(row["url"]))
            for row in parser.items[:8]]

def build_queries(q, category, platform):
    if category == "novels":
        queries = []
        if platform in ("all", "ciweimao"):
            queries.extend([f'site:ciweimao.com "{q}"', f'"{q}" "刺猬猫阅读"'])
        if platform in ("all", "qidian"):
            queries.extend([f'site:qidian.com "{q}"', f'"{q}" "起点中文网"'])
        return queries[:4]

    if category == "netdisk":
        names = {
            "ciweimao": '("刺猬猫" OR "欢乐书客")',
            "qidian": '("起点中文网" OR "起点")',
            "all": '("刺猬猫" OR "欢乐书客" OR "起点中文网" OR "起点")'
        }
        focus = names.get(platform, names["all"])
        pans = '("pan.baidu.com" OR "aliyundrive.com" OR "alipan.com" OR "pan.quark.cn" OR "cloud.189.cn" OR "123pan.com" OR "pan.xunlei.com")'
        return [f'"{q}" {focus} {pans}', f'"{q}" {focus} 网盘 分享',
                f'"{q}" {focus} 资源']

    return [f'"{q}" 图书 出版社', f'"{q}" ISBN 图书',
            f'site:nlc.cn "{q}" OR site:book.douban.com "{q}"']

def search_web(q, category, platform):
    queries = build_queries(q, category, platform)
    results, errors, jobs = [], [], []
    # All queries and engines run concurrently; a slow engine cannot block other results.
    with ThreadPoolExecutor(max_workers=8) as pool:
        for query in queries:
            for engine in ("DuckDuckGo", "Bing"):
                jobs.append((pool.submit(search_engine, engine, query), engine))
        for future, engine in jobs:
            try:
                for eng, title, url in future.result():
                    host = (urlparse(url).hostname or "").lower()
                    if category == "netdisk" and not any(h in host for h in PAN_HOSTS):
                        continue
                    label = {"novels": "中文网文网页",
                             "netdisk": "公开网盘候选",
                             "books": "中文出版书网页"}[category]
                    results.append(make_result(label, title, url,
                        "搜索引擎：" + eng))
            except Exception as exc:
                errors.append(engine + "暂不可用：" + str(exc)[:70])
    unique, seen = [], set()
    for item in results:
        if item["url"] and item["url"] not in seen:
            seen.add(item["url"])
            unique.append(item)
    return unique, errors

@app.get("/", response_class=HTMLResponse)
def home():
    with open("static/index.html", encoding="utf-8") as file:
        return HTMLResponse(file.read(), headers={"Cache-Control": "no-store"})

@app.get("/health")
def health():
    return {"ok": True, "app": "shishu-minimal"}

@app.post("/api/search")
def search(req: SearchRequest):
    query = req.query.strip()
    if not query:
        return {"count": 0, "results": [], "errors": ["请输入书名"]}
    if len(query) > 100:
        return {"count": 0, "results": [], "errors": ["搜索词最多 100 个字符"]}

    categories = ("books", "novels", "netdisk") if req.category == "all" else (req.category,)
    tasks = []
    errors, results = [], []
    with ThreadPoolExecutor(max_workers=12) as pool:
        for category in categories:
            if category == "books":
                tasks.extend([
                    pool.submit(search_google_books, query),
                    pool.submit(search_open_library, query),
                    pool.submit(search_gutenberg, query),
                    pool.submit(search_web, query, "books", req.platform)
                ])
            elif category in ("novels", "netdisk"):
                tasks.append(pool.submit(search_web, query, category, req.platform))

        for future in as_completed(tasks):
            try:
                value = future.result()
                if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], list):
                    results.extend(value[0])
                    errors.extend(value[1])
                else:
                    results.extend(value)
            except Exception as exc:
                errors.append("数据源暂不可用：" + str(exc)[:100])

    unique, seen = [], set()
    for item in results:
        key = item["url"] or (item["source"], item["title"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return {"count": len(unique), "results": unique, "errors": errors[:8]}
