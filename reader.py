"""Public chapter navigation. Cache only catalog metadata, never chapter bodies."""
import re
from collections import OrderedDict
from html import unescape
from threading import Lock, BoundedSemaphore
from time import monotonic
from urllib.parse import urlparse

import requests
from fastapi import APIRouter, HTTPException, Response

router = APIRouter()
SITES = {
    "zh": ("纵横中文网", "https://book.zongheng.com/showchapter/{}.html", "https://read.zongheng.com/chapter/{bid}/{cid}.html"),
    "sd": ("书耽", "https://www.shubl.com/book/book_detail/{}", "https://www.shubl.com/chapter/book_chapter_detail/{cid}"),
    "sf": ("菠萝包轻小说", "https://book.sfacg.com/Novel/{}/MainIndex/", "https://book.sfacg.com/Novel/{bid}/{volume}/{cid}/"),
    "ciweimao": ("刺猬猫", "https://mip.ciweimao.com/book/{}", "https://mip.ciweimao.com/chapter/{cid}"),
    "qidian": ("起点中文网", "https://m.qidian.com/book/{}/catalog/", "https://m.qidian.com/chapter/{bid}/{cid}/"),
    "qq": ("QQ阅读", "https://book.qq.com/book-chapter/{}", "https://book.qq.com/book-read/{bid}/{cid}"),
    "hongxiu": ("红袖读书", "https://www.hongxiu.com/book/{}", "https://www.hongxiu.com/chapter/{bid}/{cid}"),
    "readnovel": ("小说阅读网", "https://www.readnovel.com/book/{}", "https://www.readnovel.com/chapter/{bid}/{cid}"),
}
PATHS = {
    "www.shubl.com": ("sd", "book/book_detail"),
    "book.sfacg.com": ("sf", "Novel"),
    "www.ciweimao.com": ("ciweimao", "book"),
    "m.qidian.com": ("qidian", "book"),
    "book.qq.com": ("qq", "book-detail"),
    "www.hongxiu.com": ("hongxiu", "book"),
    "www.readnovel.com": ("readnovel", "book"),
    "www.gutenberg.org": ("pg", "ebooks"),
}
_cache = OrderedDict()
_lock = Lock()
_slots = BoundedSemaphore(6)


def reader_key(url):
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.netloc == "book.zongheng.com":
        book = re.fullmatch(r"/book/([0-9]{1,20})\.html", parsed.path)
        return "zh/"+book[1] if book else None
    site, prefix = PATHS.get(parsed.hostname, ("", ""))
    found = re.fullmatch(rf"/{prefix}/([0-9]{{1,20}})/?", parsed.path)
    if found and site and parsed.scheme == "https":
        return f"{site}/{found[1]}"


def fetch(url):
    if not _slots.acquire(blocking=False):
        raise HTTPException(503, "阅读请求较多，请稍后重试")
    try:
        with requests.get(url, headers={"User-Agent": "Mozilla/5.0 (compatible; Shishu/7.0; +https://github.com/Specter924-lab/shishu)"},
                          timeout=(3, 7), stream=True, allow_redirects=False) as r:
            if r.status_code != 200:
                raise HTTPException(502, "原站暂未返回公开页面")
            buf = bytearray()
            for block in r.iter_content(65536):
                buf.extend(block)
                if len(buf) > 6 * 1024 * 1024:
                    raise HTTPException(502, "原站页面过大，请转到原站查看")
            return buf.decode("utf-8", "replace")
    except requests.RequestException:
        raise HTTPException(502, "连接书站失败，请重试或查看原站")
    finally:
        _slots.release()


def plain(raw):
    return unescape(re.sub(r"<[^>]*>", "", raw)).strip()


def parse_catalog(site, bid, html):
    heading = re.search(r"<title>(.*?)</title>", html, re.S)
    title = plain(heading[1]) if heading else SITES[site][0]
    if site in ("hongxiu", "readnovel"):
        title = title.split("》")[0].lstrip("《")
    elif site == "qq":
        title = title.split("_")[0]
    else:
        title = title.split("最新章节")[0]
    pattern = (r'<p class="author">([^<]*?)\s*著\s*/' if site == "ciweimao"
               else r'property="og:novel:author" content="([^"]+)"')
    if site == "zh":
        pattern = r'作者：</i>\s*<a[^>]*>([^<]+)</a>'
    elif site == "sd":
        pattern = r'<title>[^<]*?最新章节\(([^)]+)\)'
    elif site == "sf":
        title = title.split("目录列表")[0]
        pattern = r'<meta name="author" content="([^"]+)"'
    author = re.search(pattern, html)
    entries = {}
    def add(cid, label, locked):
        label = plain(label)
        if label:
            entries[cid] = {"id": cid, "name": label, "locked": locked}

    if site == "zh":
        for cls,cid,label in re.findall(rf'<li class="([^"]*)">\s*<a\s+href="https://book\.zongheng\.com/chapter/{bid}/(\d+)\.html"[^>]*>(.*?)</a>',html,re.S):
            add(cid,label,cls.strip()!="col-4")
    elif site == "sd":
        for block in html.split('<span class="chapter_item">')[1:]:
            block=block.split('</span>',1)[0]
            item=re.search(r'<a href="https://www\.shubl\.com/chapter/book_chapter_detail/(\d+)"[^>]*>(.*?)</a>',block,re.S)
            if item:
                add(item[1],item[2],bool(re.search(r'\b(lock|vip)\b',block,re.I)))
    elif site == "sf":
        for volume,cid,label,cls in re.findall(rf'<a href="/Novel/{bid}/(\d+)/(\d+)/" title="([^"]+)" class="([^"]*)"',html):
            add(cid,label,bool(cls.strip()))
            if cid in entries:
                entries[cid]["volume"]=volume
    elif site == "ciweimao":
        for cid, raw in re.findall(r'<li[^>]*>\s*<a href="https://mip\.ciweimao\.com/chapter/([0-9]+)"[^>]*>(.*?)</a>', html, re.S):
            add(cid, raw, "icon-lock" in raw)
    elif site == "qidian":
        for cid, body in re.findall(rf'<a class="_chapterItem_[^"]*" href="//m\.qidian\.com/chapter/{bid}/([0-9]+)/"[^>]*>(.*?)</a>', html, re.S):
            name = re.search(r"<h2[^>]*>(.*?)</h2>", body, re.S)
            if name:
                add(cid, name[1], not re.search(r">\s*免费\s*<", body))
    elif site == "qq":
        for cid, label, tail in re.findall(rf'href="//book\.qq\.com/book-read/{bid}/([0-9]+)"[^>]*>\s*<span class="name"[^>]*>(.*?)</span>(.*?)</li>', html, re.S):
            add(cid, label, 'class="lock' in tail)
        entries = dict(sorted(entries.items(), key=lambda pair: int(pair[0])))
    else:
        for header, body in re.findall(r'<h3>(.*?)</h3>\s*<ul class="cf">(.*?)</ul>', html, re.S):
            locked = 'class="free"' not in header or 'class="vip"' in header
            for cid, label, tail in re.findall(rf'<li data-rid="[0-9]+"><a href="/chapter/{bid}/([0-9]+)"[^>]*>(.*?)</a>(.*?)</li>', body, re.S):
                add(cid, label, locked or "iconfont" in tail)
    if not entries:
        raise HTTPException(502, "暂时读不到目录，试试原站或备用来源")
    return {"title": title, "author": plain(author[1]) if author else "", "source": SITES[site][0], "url": SITES[site][1].format(bid),
            "entries": list(entries.values())}


def catalog_for(site, bid, refresh=False):
    if site not in SITES or not re.fullmatch(r"[0-9]{1,20}", bid):
        raise HTTPException(404, "书源或书号无效")
    key = site, bid
    with _lock:
        cached = _cache.get(key)
        if not refresh and cached and monotonic() - cached[0] < 300:
            _cache.move_to_end(key)
            return cached[1]
    data = parse_catalog(site, bid, fetch(SITES[site][1].format(bid)))
    if site=="sf" and not data["author"]:
        try:
            page=fetch(f"https://book.sfacg.com/Novel/{bid}/")
            meta=re.search(r'<meta name="keywords" content="([^"]+)">',page)
            if meta and meta[1].startswith(data["title"]+","):
                data["author"]=plain(meta[1][len(data["title"])+1:])
        except HTTPException:
            pass
    with _lock:
        _cache[key] = monotonic(), data
        _cache.move_to_end(key)
        while len(_cache) > 32:
            _cache.popitem(last=False)
    return data


def paragraphs(site, html):
    if site == "zh":
        pattern = r'<div class="content" data-prescription="0" data-decoder="">(.*?)</div>'
    elif site == "sf":
        pattern = r'<div [^>]*id="ChapterBody"[^>]*>(.*?)</div>'
    elif site == "qidian":
        if not re.search(r'"vipStatus"\s*:\s*0\b', html):
            return []
        pattern = r'<main id="c-[0-9]+"[^>]*>(.*?)</main>'
    elif site in ("ciweimao","sd"):
        pattern = r'<div class="read-bd" id="J_BookRead">(.*?)</div>'
    elif site == "qq":
        pattern = r'<div id="article" class="chapter-content isTxt"[^>]*>(.*?)</div>'
    else:
        if not re.search(r'\bvipStatus\s*:\s*0\b', html):
            return []
        pattern = r'<div class="read-content j_readContent">(.*?)</div>'
    block = re.search(pattern, html, re.S)
    if not block:
        return []
    parts = re.split(r"<p\b[^>]*>", block[1])[1:]
    out = []
    for part in parts:
        part = re.split(r"</p>|<script\b|<style\b", part, flags=re.I)[0]
        if site == "ciweimao":
            part = re.split(r"<(?:span|a)\b", part)[0]
        line = plain(part)
        if line:
            out.append(line)
    return out


@router.get("/api/reader/{site}/{bid}")
def catalog(site: str, bid: str, refresh: bool = False):
    return catalog_for(site, bid, refresh)


@router.get("/api/reader/{site}/{bid}/{cid}")
def chapter(site: str, bid: str, cid: str, response: Response):
    data = catalog_for(site, bid)
    entry = next((row for row in data["entries"] if row["id"] == cid), None)
    if not entry:
        raise HTTPException(404, "目录中没有这章，请刷新目录")
    url = SITES[site][2].format(bid=bid, cid=cid, volume=entry.get("volume",""))
    response.headers["Cache-Control"] = "private, no-store"
    if entry["locked"]:
        return {"locked": True, "url": url, "paragraphs": []}
    try:
        lines = paragraphs(site, fetch(url))
    except HTTPException:
        if site not in ("zh","sd","sf"):
            raise
        lines = []
    if not lines and site=="zh" and entry==data["entries"][0]:
        # The publisher also embeds a named first-chapter preview on the book page.
        import json
        try:
            detail=f"https://www.zongheng.com/detail/{bid}"
            page=fetch(detail)
            sample=re.search(r'firstChapterName:("(?:[^"\\]|\\.)*"),firstChapterContent:("(?:[^"\\]|\\.)*")',page)
            if (sample and f'//read.zongheng.com/chapter/{bid}/{cid}.html"' in page
                    and json.loads(sample[1])==entry["name"]):
                preview=[plain(t) for t in re.findall(r"<p>(.*?)</p>",json.loads(sample[2]),re.S) if plain(t)]
                if preview:
                    return {"url":detail,"paragraphs":preview,"locked":False,
                            "source":"纵横中文网 · 作品页试读","name":entry["name"]}
        except (HTTPException,ValueError):
            pass
    return {"url": url, "paragraphs": lines, "locked": False}

def recent_catalogs():
    with _lock:
        return [(key, data) for key, (stamp, data) in reversed(_cache.items()) if monotonic()-stamp < 300]
