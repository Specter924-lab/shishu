import re
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urlparse, parse_qs, unquote

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="拾书")
app.mount("/static", StaticFiles(directory="static"), name="static")

TIMEOUT = 15
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Shishu/1.0)",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5"
}

class SearchRequest(BaseModel):
    query: str
    category: str = "all"
    platform: str = "all"

def get_json(url, params=None):
    r = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()

def make_result(source, title, url, description="", authors=None):
    return {"source": source, "title": title or "未提供标题",
            "url": url or "", "description": description or "",
            "authors": authors or []}

def search_google_books(q):
    data = get_json("https://www.googleapis.com/books/v1/volumes",
                    {"q": f'intitle:{q}', "maxResults": 12})
    out = []
    for x in data.get("items", []):
        v = x.get("volumeInfo", {})
        out.append(make_result("Google Books", v.get("title"),
            v.get("previewLink") or v.get("infoLink"),
            v.get("description", ""), v.get("authors", [])))
    return out

def search_open_library(q):
    data = get_json("https://openlibrary.org/search.json", {"q": q, "limit": 12})
    out = []
    for x in data.get("docs", []):
        key = x.get("key", "")
        out.append(make_result("Open Library", x.get("title"),
            "https://openlibrary.org" + key if key else "",
            "", x.get("author_name", [])))
    return out

def search_gutenberg(q):
    data = get_json("https://gutendex.com/books/", {"search": q})
    out = []
    for x in data.get("results", [])[:12]:
        out.append(make_result("Gutenberg", x.get("title"),
            f"https://www.gutenberg.org/ebooks/{x.get('id')}",
            "公版电子书目录及下载入口",
            [a.get("name", "") for a in x.get("authors", [])]))
    return out

class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items, self.active, self.in_h2 = [], None, False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class", "")
        if tag == "h2":
            self.in_h2 = True
        if tag == "a" and ("result__a" in cls or "b_title" in cls
                           or "result-link" in cls or self.in_h2):
            self.active = {"title": "", "url": a.get("href", "")}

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
        r = requests.post("https://html.duckduckgo.com/html/",
                          data={"q": query}, headers=HEADERS, timeout=TIMEOUT)
    else:
        r = requests.get("https://www.bing.com/search",
                         params={"q": query, "count": 8},
                         headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    parser = LinkParser()
    parser.feed(r.text)
    return [(engine, x["title"].strip(), unwrap_url(x["url"]))
            for x in parser.items[:8]]

def build_queries(q, category, platform):
    if category == "novels":
        queries = []
        if platform in ("all", "ciweimao"):
            queries += [f'site:ciweimao.com "{q}"',
                        f'"{q}" "刺猬猫阅读"', f'"{q}" "欢乐书客"']
        if platform in ("all", "qidian"):
            queries += [f'site:qidian.com "{q}"',
                        f'site:book.qidian.com "{q}"',
                        f'"{q}" "起点中文网"']
    elif category == "netdisk":
        names = {
            "ciweimao": '"刺猬猫" OR "欢乐书客"',
            "qidian": '"起点中文网" OR "起点"',
            "all": '"刺猬猫" OR "欢乐书客" OR "起点中文网"'
        }
        focus = names.get(platform, names["all"])
        queries = [f'"{q}" ({focus}) ({pan})' for pan in [
            '"百度网盘" OR "pan.baidu.com"',
            '"阿里云盘" OR "aliyundrive.com" OR "alipan.com"',
            '"夸克网盘" OR "pan.quark.cn"',
            '"天翼云盘" OR "cloud.189.cn"',
            '"123云盘" OR "123pan.com"',
            '"迅雷云盘" OR "pan.xunlei.com"']]
        queries.append(f'"{q}" ({focus}) 网盘')
    else:
        queries = [f'"{q}" 图书 出版社', f'"{q}" ISBN 图书',
                   f'site:nlc.cn "{q}"', f'site:book.douban.com "{q}"']
    return list(dict.fromkeys(queries))[:8]

def search_web(q, category, platform):
    queries = build_queries(q, category, platform)
    hosts = ["pan.baidu.com", "aliyundrive.com", "alipan.com",
             "pan.quark.cn", "cloud.189.cn", "123pan.com",
             "pan.xunlei.com", "drive.google.com", "1drv.ms",
             "onedrive.live.com"]
    results, errors, jobs = [], [], []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for query in queries:
            for engine in ("DuckDuckGo", "Bing"):
                jobs.append((pool.submit(search_engine, engine, query), engine, query))
        for future, engine, query in jobs:
            try:
                for eng, title, url in future.result():
                    host = (urlparse(url).hostname or "").lower()
                    if category == "netdisk" and not any(h in host for h in hosts):
                        continue
                    label = {"novels": "中文网文网页",
                             "netdisk": "公开网盘候选",
                             "books": "中文出版书网页"}.get(category, "网页搜索")
                    results.append(make_result(label, title, url,
                        f"搜索引擎：{eng}；关键词：{query}"))
            except Exception as e:
                errors.append(f"{engine}：{str(e)[:100]}")
    seen, unique = set(), []
    for x in results:
        if x["url"] and x["url"] not in seen:
            seen.add(x["url"])
            unique.append(x)
    return unique, errors

@app.get("/", response_class=HTMLResponse)
def home():
    with open("static/index.html", encoding="utf-8") as f:
        return f.read()

@app.get("/health")
def health():
    return {"ok": True, "app": "shishu-minimal"}

@app.post("/api/search")
def search(req: SearchRequest):
    q = req.query.strip()
    if not q:
        return {"count": 0, "results": [], "errors": ["请输入书名"]}
    if len(q) > 100:
        return {"count": 0, "results": [], "errors": ["搜索词最多 100 个字符"]}
    results, errors = [], []
    if req.category in ("all", "books"):
        for fn in (search_google_books, search_open_library, search_gutenberg):
            try:
                results.extend(fn(q))
            except Exception as e:
                errors.append(f"{fn.__name__}：{str(e)[:100]}")
        web, err = search_web(q, "books", req.platform)
        results.extend(web)
        errors.extend(err)
    if req.category in ("all", "novels", "netdisk"):
        cats = ("novels", "netdisk") if req.category == "all" else (req.category,)
        for cat in cats:
            web, err = search_web(q, cat, req.platform)
            results.extend(web)
            errors.extend(err)
    seen, unique = set(), []
    for x in results:
        key = x["url"] or (x["source"], x["title"])
        if key not in seen:
            seen.add(key)
            unique.append(x)
    return {"count": len(unique), "results": unique, "errors": errors[:8]}
