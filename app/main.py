"""
Bilibili 视频音频下载器 - FastAPI 后端
"""

import os
import re
import html
import secrets
import threading
import hashlib
import json
import time
import asyncio
import logging
from pathlib import Path
from typing import Optional
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler

from fastapi import FastAPI, HTTPException, Form, Request
from fastapi.responses import HTMLResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from urllib.parse import quote
import uuid

import yt_dlp
from downloader import task_manager, downloader


# 配置日志
BASE_DIR = Path(__file__).parent
LOG_DIR = BASE_DIR.parent / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# 创建统一的 logger
def setup_logger(name: str) -> logging.Logger:
    """创建带请求ID支持的 logger"""
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)

    # 避免重复添加 handler
    if logger.handlers:
        return logger

    # 控制台 handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - [%(request_id)s] - %(message)s',
        defaults={'request_id': '-'}
    )
    console_handler.setFormatter(console_formatter)

    # 文件 handler - 按天分割，保留 7 天
    file_handler = TimedRotatingFileHandler(
        LOG_DIR / "app.log",
        when='midnight',
        interval=1,
        backupCount=7,
        encoding='utf-8'
    )
    file_handler.setLevel(logging.INFO)
    file_formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - [%(request_id)s] - %(message)s'
    )
    file_handler.setFormatter(file_formatter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)

    return logger

# 使用 custom filter 添加 request_id
class RequestIdFilter(logging.Filter):
    def filter(self, record):
        record.request_id = getattr(record, 'request_id', '-')
        return True

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# 检查是否已配置过
if not logger.handlers:
    # 控制台 handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_formatter = logging.Formatter(
        '%(asctime)s - %(levelname)s - [%(request_id)s] - %(message)s'
    )
    console_handler.setFormatter(console_formatter)
    console_handler.addFilter(RequestIdFilter())

    # 文件 handler - 按天分割，保留 7 天
    file_handler = TimedRotatingFileHandler(
        LOG_DIR / "app.log",
        when='midnight',
        interval=1,
        backupCount=7,
        encoding='utf-8'
    )
    file_handler.setLevel(logging.INFO)
    file_formatter = logging.Formatter(
        '%(asctime)s - %(levelname)s - [%(request_id)s] - %(message)s'
    )
    file_handler.setFormatter(file_formatter)
    file_handler.addFilter(RequestIdFilter())

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    logger.propagate = False


# 创建 FastAPI 应用
app = FastAPI(
    title="Bilibili 音频下载器",
    description="从Bilibili视频下载音频",
    version="1.0.0"
)


# 应用启动事件
@app.on_event("startup")
async def startup_event():
    logger.info(f"服务启动，日志目录: {LOG_DIR}")

# 前后端同源部署（页面与接口都由本服务提供），无需 CORS。
# 此处曾配置 allow_origins=["*"] + allow_credentials=True：浏览器规范禁止通配符
# 与凭据搭配，Starlette 遇到该组合会回显请求的 Origin，实际退化成
# “任意来源均可携带凭据访问”，属于不应存在的攻击面。
# 若将来确实需要跨域，请改为显式的来源白名单。

# 获取项目根目录
BASE_DIR = Path(__file__).parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
COVERS_DIR = DOWNLOADS_DIR / "covers"
COVERS_DIR.mkdir(parents=True, exist_ok=True)

# 配置静态文件
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
app.mount("/covers", StaticFiles(directory=str(COVERS_DIR)), name="covers")


# 前端资源禁用缓存：让浏览器每次都重新加载 /static、/covers 和首页 HTML，
# 避免改完前端看不到效果。音频 /download 不在其中——那类文件体积大且带
# Range 支持，禁缓存会导致每次播放/拖动都重新传输。
@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif path.startswith("/covers"):
        # 封面按歌曲标题命名且 URL 带 ?v=mtime 版本号，可放心让浏览器缓存
        response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.get("/", response_class=HTMLResponse)
async def index():
    """主页 - 返回 Web 界面"""
    html_file = BASE_DIR / "templates" / "index.html"
    return HTMLResponse(content=html_file.read_text(encoding='utf-8'))


@app.post("/download")
async def start_download(url: str = Form(...), request: Request = None):
    """
    启动下载任务

    Args:
        url: Bilibili 视频链接
        request: 请求对象，用于获取客户端信息

    Returns:
        task_id: 任务ID，用于查询进度
    """
    # 获取客户端 IP
    client_ip = request.client.host if request else "unknown"
    req_id = str(uuid.uuid4())[:8]

    # 验证 URL
    if not url or not url.strip():
        logger.warning(f"[{req_id}] 下载失败: 空的URL, 客户端: {client_ip}")
        raise HTTPException(status_code=400, detail="请输入视频链接")

    url = url.strip()

    # 从混合文本中提取 URL（用户常把标题和链接一起粘贴）
    # 匹配 http(s):// 开头的 URL，取第一个
    url_match = re.search(r'https?://[^\s\]}）)。]+', url)
    if url_match:
        url = url_match.group(0).rstrip('，,。.')

    # b23.tv 短链接：API 兜底需要 BV/av 号，先解析重定向获取完整 URL
    # 用 httpx 跟随重定向（即使目标返回 412 也能拿到最终 URL）
    if 'b23.tv' in url:
        try:
            import httpx as _hx
            with _hx.Client(timeout=10, follow_redirects=True, trust_env=False) as _c:
                _r = _c.get(url, headers={'User-Agent': 'Mozilla/5.0'})
                url = str(_r.url)
            logger.info(f"[{req_id}] b23.tv 短链解析: {url}")
        except Exception as e:
            logger.warning(f"[{req_id}] b23.tv 重定向解析失败: {e}")

    # 简单的 URL 验证
    if 'bilibili.com' not in url and 'b23.tv' not in url:
        logger.warning(f"[{req_id}] 下载失败: 无效的URL - {url}, 客户端: {client_ip}")
        raise HTTPException(status_code=400, detail="请输入有效的Bilibili视频链接")

    # 创建任务
    task_id = task_manager.create_task(url=url)
    logger.info(f"[{req_id}] ========== 新建下载任务 ==========")
    logger.info(f"[{req_id}] 任务ID: {task_id}")
    logger.info(f"[{req_id}] 客户端IP: {client_ip}")
    logger.info(f"[{req_id}] 视频URL: {url}")

    # 后台线程执行下载，立即返回 task_id（前端轮询任务列表查看排队/进度/失败）
    # download() 内部已处理业务异常；这里兜底防止意外异常导致任务永远停在非终态。
    loop = asyncio.get_event_loop()

    def _run_download():
        try:
            downloader.download(url, task_id)
        except Exception as e:
            logger.error(f"[{req_id}] 下载线程异常: {e}")
            task_manager.update_task(
                task_id, status='error', progress=0,
                message=f"下载失败: {e}", error=str(e)
            )

    loop.run_in_executor(None, _run_download)
    logger.info(f"[{req_id}] 任务已加入队列")
    return {"task_id": task_id, "message": "下载任务已启动"}


# B 站搜索相关的公共工具

import httpx  # noqa: E402  (依赖在文件顶部已 import，重复 import 在 try 内会更紧凑，这里保持显式)
import re  # noqa: E402
from urllib.parse import quote  # noqa: E402

BILI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
BILI_PAGE_SIZE = 50
# B 站 all/v2 未登录态实际单页最多 20（无 SESSDATA 时被截断）
BILI_ALL_V2_EFFECTIVE_PAGE_SIZE = 20


# ========== wbi 签名 ==========
# B 站自 2026 年起对 x/space/arc/search 等接口强制要求 wbi 签名 + 登录态。
# 签名方式：从 /x/web-interface/nav 取 wbi_img 的两个 key，按固定重排表
# 截取前 32 位得 mixin_key；再把参数按 key 排序、追加 wts 后做 MD5。

WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


def _bili_sessdata() -> str:
    """读取 B 站登录 Cookie（SESSDATA）。未配置时返回空串。"""
    for var in ("BILI_SESSDATA", "SESSDATA"):
        val = os.environ.get(var, "").strip()
        if val:
            return val
    # 也支持项目根目录的 .env（简单的 KEY=VALUE 解析，不引入新依赖）
    env_file = Path(__file__).parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() in ("BILI_SESSDATA", "SESSDATA"):
                return v.strip().strip('"').strip("'")
    return ""


async def _get_mixin_key(client: httpx.AsyncClient, headers: dict | None = None) -> tuple[str, bool, str]:
    """从 nav 接口获取 wbi_img 计算 mixin_key，同时返回是否已登录（SESSDATA 有效）"""
    hdrs = headers or {"User-Agent": BILI_UA, "Referer": "https://www.bilibili.com/"}
    resp = await client.get("https://api.bilibili.com/x/web-interface/nav", headers=hdrs)
    data = resp.json().get("data") or {}
    wbi_img = data.get("wbi_img") or {}
    img_key = (wbi_img.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
    sub_key = (wbi_img.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
    raw = img_key + sub_key
    mixin = "".join(raw[i] for i in WBI_MIXIN_KEY_ENC_TAB if i < len(raw))[:32]
    return mixin, bool(data.get("isLogin")), str(data.get("uname") or "")


def _wbi_sign(params: dict, mixin_key: str) -> dict:
    """给参数加上 wts 与 w_rid，返回可直接作为 query 的 dict"""
    signed = dict(params)
    signed["wts"] = int(datetime.now().timestamp())
    # B 站要求按 key 升序拼接
    query = "&".join(f"{quote(str(k))}={quote(str(v))}"
                     for k, v in sorted(signed.items()))
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode()).hexdigest()
    return signed


def _normalize_pic(pic: str) -> str:
    if pic.startswith("//"):
        return "https:" + pic
    return pic


def _strip_html(text: str) -> str:
    return re.sub(r'<[^>]*>', '', text or "")


def _name_key(text: str) -> str:
    """UP 主名称比较用：忽略大小写与多余空白（实际昵称可能是 小Lin说，用户会输 小lin说）"""
    return " ".join((text or "").strip().casefold().split())


def _build_result_item(item: dict) -> dict | None:
    arcurl = item.get("arcurl", "")
    bvid = item.get("bvid", "")
    if not arcurl and bvid:
        arcurl = f"https://www.bilibili.com/video/{bvid}"
    if not arcurl or arcurl == "https://www.bilibili.com/video/":
        return None
    return {
        "aid": item.get("aid", ""),
        "title": _strip_html(item.get("title", "")),
        "pic": _normalize_pic(item.get("pic", "")),
        "author": item.get("author", ""),
        "duration": item.get("duration", "") or item.get("length", ""),
        "description": item.get("description", ""),
        "bvid": bvid,
        "arcurl": arcurl,
        "url": arcurl,
    }


@app.get("/search")
async def search_bilibili(keyword: str, pages: int = 3, request: Request = None):
    """
    搜索 Bilibili 视频

    为了让用户一次看到 ~50 条结果（单页 B 站只给 20 条），后端自动连续翻
    `pages` 页（默认 3 页），按 bvid 去重后合并返回。最多翻 6 页以避免被 B
    站风控。

    Args:
        keyword: 搜索关键词
        pages: 要合并的页数（1-6，默认 3，对应 ~50 条去重结果）
        request: 请求对象

    Returns:
        {results, page_count, fetched, has_more, total}
    """
    client_ip = request.client.host if request else "unknown"
    req_id = str(uuid.uuid4())[:8]

    if not keyword or not keyword.strip():
        logger.warning(f"[{req_id}] 搜索失败: 空的关键词, 客户端: {client_ip}")
        raise HTTPException(status_code=400, detail="请输入搜索关键词")

    keyword = keyword.strip()
    pages = max(1, min(6, int(pages)))
    logger.info(f"[{req_id}] 搜索请求: {keyword}, pages={pages}, 客户端: {client_ip}")

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, trust_env=False) as client:
            # 1. 先访问 B 站首页拿 cookies
            await client.get("https://www.bilibili.com")

            search_url = "https://api.bilibili.com/x/web-interface/search/all/v2"
            headers = {
                "User-Agent": BILI_UA,
                "Referer": "https://www.bilibili.com",
            }

            # 2. 顺序翻 N 页（带 ~200ms 间隔，避免触发 -412 风控）
            seen = set()
            merged: list[dict] = []
            last_total = 0
            page_with_full = 0  # 凑满 20 条的页数，用来估 has_more

            for p in range(1, pages + 1):
                if p > 1:
                    await asyncio.sleep(0.2)

                resp = await client.get(
                    search_url,
                    params={"keyword": keyword, "page": p, "page_size": BILI_PAGE_SIZE},
                    headers=headers,
                )
                data = resp.json()

                if data.get("code") != 0:
                    logger.warning(f"[{req_id}] 第 {p} 页 API 错误: {data.get('message')}")
                    break

                video_module = None
                for module in data.get("data", {}).get("result", []):
                    if module.get("result_type") == "video":
                        video_module = module
                        break
                if not video_module:
                    logger.warning(f"[{req_id}] 第 {p} 页无 video 模块")
                    break

                video_list = video_module.get("data", []) or []
                last_total = int(video_module.get("total", 0) or 0)
                if len(video_list) >= BILI_ALL_V2_EFFECTIVE_PAGE_SIZE:
                    page_with_full += 1

                for item in video_list:
                    normalized = _build_result_item(item)
                    if not normalized:
                        continue
                    bvid = normalized.get("bvid")
                    if bvid and bvid in seen:
                        continue
                    if bvid:
                        seen.add(bvid)
                    merged.append(normalized)

            logger.info(
                f"[{req_id}] 合并 {pages} 页去重后: {len(merged)} 条, "
                f"total={last_total}, 满页数={page_with_full}"
            )

            if merged:
                logger.info(f"[{req_id}] 示例 URL: {merged[0]['url']}")

            # has_more 仍然不靠谱（未登录 total 不可用），按"最后一页凑满了"判断
            has_more = page_with_full == pages

            return {
                "results": merged,
                "page_count": pages,
                "fetched": len(merged),
                "has_more": has_more,
                "total": last_total,
            }

    except httpx.TimeoutException:
        logger.error(f"[{req_id}] 搜索超时")
        raise HTTPException(status_code=504, detail="搜索超时，请重试")
    except Exception as e:
        logger.error(f"[{req_id}] 搜索失败: {e}")
        raise HTTPException(status_code=500, detail=f"搜索失败: {str(e)}")


@app.get("/author")
async def search_author(name: str, page: int = 1, page_size: int = 20,
                        request: Request = None):
    """
    按 UP 主名称搜索该作者的作品（单页拉取，按需加载更多）

    优先走「登录态 + wbi 签名」的空间接口（x/space/wbi/arc/search）：
    先用 search/all/v2 的 bili_user 模块定位 mid，再用 mid 翻页取该 UP主的作品，
    结果完整且不受关键词相关性排序影响。

    未配置 SESSDATA 时回退到「关键词搜索 + author 字段过滤」：
    该模式下结果不完整 —— B 站搜索按关键词相关性排序，该 UP主的作品只有恰好排进
    候选才会出现（实测命中率在 0%~38% 间波动）。

    一次只返回一页，由前端「加载更多」驱动后续翻页。早期版本一次性合并多页，
    单次请求可达 300 条，既慢又容易触发 B 站 412 风控。

    另外只支持真实 UP 主名而非歌手名：搜"周杰伦"命中的是翻唱账号，发布者并非周杰伦。

    Args:
        name: UP 主名称
        page: 页码（从 1 开始）
        page_size: 每页条数（1-50，默认 20）
        request: 请求对象

    Returns:
        {results, author, mid, source, partial, page, has_more, total, ...}
    """
    client_ip = request.client.host if request else "unknown"
    req_id = str(uuid.uuid4())[:8]

    if not name or not name.strip():
        logger.warning(f"[{req_id}] 作者搜索失败: 空的关键词, 客户端: {client_ip}")
        raise HTTPException(status_code=400, detail="请输入作者名")

    page = max(1, int(page))
    page_size = max(1, min(50, int(page_size)))

    name = name.strip()
    sessdata = _bili_sessdata()

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, trust_env=False) as client:
            await client.get("https://www.bilibili.com")

            headers = {"User-Agent": BILI_UA, "Referer": "https://www.bilibili.com/"}
            if sessdata:
                # 放进 cookie jar，保留首页下发的 buvid3 等风控 cookie
                client.cookies.set("SESSDATA", sessdata, domain=".bilibili.com")

            search_url = "https://api.bilibili.com/x/web-interface/search/all/v2"

            # ---- 第一步：用 all/v2 的 bili_user 模块定位 UP 主 mid ----
            author_mid = None
            author_fans = None
            matched_uid = False
            matched_name = None
            sessdata_expired = False
            resp = await client.get(
                search_url,
                params={"keyword": name, "page": 1, "page_size": BILI_PAGE_SIZE},
                headers=headers,
            )
            data = resp.json()
            if data.get("code") == 0:
                user_mod = next(
                    (m for m in data.get("data", {}).get("result", [])
                     if m.get("result_type") == "bili_user"), None
                )
                candidates = (user_mod or {}).get("data") or []
                # 优先精确匹配；UP 主名常带前后缀（如搜"半佛仙人"其真名是
                # "硬核的半佛仙人"），精确匹配失败再退而求其次取包含关系
                target_key = _name_key(name)
                for exact in (True, False):
                    for u in candidates:
                        uname = (u.get("uname") or "").strip()
                        uname_key = _name_key(uname)
                        hit = (uname_key == target_key) if exact else (target_key in uname_key or uname_key in target_key)
                        if hit and u.get("mid"):
                            author_mid = u.get("mid")
                            author_fans = u.get("fans")
                            matched_name = uname
                            matched_uid = (uname_key == target_key)
                            if not matched_uid:
                                logger.info(f"[{req_id}] UP主名模糊匹配: 输入 {name!r} -> {uname!r}")
                            elif uname != name:
                                logger.info(f"[{req_id}] UP主名大小写匹配: 输入 {name!r} -> {uname!r}")
                            break
                    if author_mid:
                        break

            canonical_name = matched_name or name

            # ---- 第二步：有登录态则用 wbi 签名直接拉该 UP主的作品列表 ----
            if sessdata and author_mid:
                try:
                    mixin_key, is_login, _login_uname = await _get_mixin_key(client, headers=headers)
                    if not is_login:
                        sessdata_expired = True
                        raise RuntimeError("B 站登录态 SESSDATA 已失效（nav.isLogin=false）")
                    total = 0
                    arc_results = []

                    def _space_params(pn, ps):
                        return _wbi_sign({
                            "mid": author_mid, "pn": pn, "ps": ps,
                            "order": "pubdate", "platform": "web",
                            "web_location": "1550101",
                        }, mixin_key)

                    params = _space_params(page, page_size)
                    r = await client.get(
                        "https://api.bilibili.com/x/space/wbi/arc/search",
                        params=params, headers=headers)

                    # B 站风控会返回 412 或非 JSON，指数退避后重试
                    j = None
                    for attempt in range(4):
                        if r.status_code == 412:
                            backoff = 2.0 * (attempt + 1)
                            logger.warning(
                                f"[{req_id}] 空间接口第 {page} 页触发 412 风控，"
                                f"{backoff:.0f}s 后重试 ({attempt + 1}/4)"
                            )
                            await asyncio.sleep(backoff)
                            params = _space_params(page, page_size)  # 重新签名，wts 需刷新
                            r = await client.get(
                                "https://api.bilibili.com/x/space/wbi/arc/search",
                                params=params, headers=headers)
                            continue
                        try:
                            j = r.json()
                            break
                        except ValueError:
                            logger.warning(
                                f"[{req_id}] 空间接口返回非 JSON（HTTP {r.status_code}），重试"
                            )
                            await asyncio.sleep(1.5)
                            params = _space_params(page, page_size)
                            r = await client.get(
                                "https://api.bilibili.com/x/space/wbi/arc/search",
                                params=params, headers=headers)
                    if j is None:
                        logger.warning(f"[{req_id}] 空间接口重试后仍失败，回退关键词模式")
                    elif j.get("code") != 0:
                        logger.warning(f"[{req_id}] 空间接口: {j.get('message')}")
                    else:
                        vlist = (((j.get("data") or {}).get("list") or {}).get("vlist")) or []
                        total = int((((j.get("data") or {}).get("page") or {}).get("count")) or 0)
                        for v in vlist:
                            item = {
                                "aid": v.get("aid", ""),
                                "title": _strip_html(v.get("title", "")),
                                "pic": _normalize_pic(v.get("pic", "")),
                                "author": canonical_name,
                                "duration": str(v.get("length", "")),
                                "description": v.get("description", ""),
                                "bvid": v.get("bvid", ""),
                                "arcurl": f"https://www.bilibili.com/video/{v.get('bvid','')}",
                            }
                            item["url"] = item["arcurl"]
                            arc_results.append(item)

                        if arc_results:
                            has_more = page * page_size < total
                            logger.info(
                                f"[{req_id}] wbi 第 {page} 页: {len(arc_results)} 条"
                                f"（共 {total}）"
                            )
                            return {
                                "results": arc_results, "author": name, "mid": author_mid,
                                "fans": author_fans, "source": "space", "partial": False,
                                "page": page, "fetched": len(arc_results),
                                "has_more": has_more, "total": total,
                            }
                        if total == 0:
                            # 确实没有作品，或页码越界
                            return {
                                "results": [], "author": name, "mid": author_mid,
                                "fans": author_fans, "source": "space", "partial": False,
                                "page": page, "fetched": 0,
                                "has_more": False, "total": total,
                                "message": "该 UP 主没有公开作品" if page == 1 else "没有更多了",
                            }
                        logger.warning(f"[{req_id}] wbi 该页为空，回退关键词模式")
                    logger.warning(f"[{req_id}] wbi 未返回结果，回退关键词模式")
                except Exception as e:
                    logger.warning(f"[{req_id}] wbi 接口异常，回退关键词模式: {e}")

            # ---- 第三步：回退 —— 关键词搜索 + author 精确过滤 ----
            seen: set = set()
            total = 0
            # 关键词模式下作品是散落在搜索结果里的，只能扫有限几页候选，
            # 再把匹配到的按 offset 切片返回给前端翻页
            SCAN_PAGES = 4
            matched_all: list[dict] = []

            for p in range(1, SCAN_PAGES + 1):
                if p > 1:
                    await asyncio.sleep(0.25)   # 避免触发 -412 风控

                resp = await client.get(
                    search_url,
                    params={"keyword": name, "page": p, "page_size": BILI_PAGE_SIZE},
                    headers=headers,
                )
                data = resp.json()
                if data.get("code") != 0:
                    logger.warning(f"[{req_id}] 第 {p} 页 API 错误: {data.get('message')}")
                    break

                modules = data.get("data", {}).get("result", []) or []
                video_mod = next(
                    (m for m in modules if m.get("result_type") == "video"), None
                )
                if video_mod is None:
                    break

                video_list = video_mod.get("data") or []
                total = int(video_mod.get("total", 0) or 0)
                if not video_list:
                    break

                for item in video_list:
                    bvid = item.get("bvid")
                    if not bvid or bvid in seen:
                        continue
                    seen.add(bvid)

                    # 只保留发布者就是该 UP 主的作品（大小写不敏感）
                    if _name_key(item.get("author")) != _name_key(canonical_name):
                        continue

                    normalized = _build_result_item(item)
                    if normalized:
                        normalized["author"] = item.get("author", "")
                        matched_all.append(normalized)

            matched_count = len(matched_all)
            offset = (page - 1) * page_size
            merged = matched_all[offset:offset + page_size]

            logger.info(
                f"[{req_id}] 关键词回退模式: 候选 {len(seen)} -> 匹配 {matched_count}"
                f"，返回第 {page} 页 {len(merged)} 条"
            )

            if not merged:
                hint = ("未找到该 UP 主。这里搜的是 UP 主名而非歌手名"
                        "（例如搜“周杰伦”会命中翻唱账号，发布者并不是周杰伦）")
                if sessdata_expired:
                    hint += "；B 站登录态 SESSDATA 已失效，请更新 .env 中的 BILI_SESSDATA 后重启服务"
                return {
                    "results": [], "author": name, "mid": author_mid,
                    "fans": author_fans, "source": "keyword", "partial": True,
                    "page": page, "fetched": 0,
                    "has_more": False, "total": matched_count, "message": hint,
                    "sessdata_expired": sessdata_expired,
                }

            return {
                "results": merged, "author": name, "matched_author": canonical_name,
                "mid": author_mid,
                "fans": author_fans, "source": "keyword",
                "partial": True,     # 关键词模式下结果必然不完整
                "candidates": len(seen),
                "page": page, "fetched": len(merged),
                "has_more": offset + len(merged) < matched_count,
                "total": matched_count,
                "sessdata_expired": sessdata_expired,
            }

    except httpx.TimeoutException:
        logger.error(f"[{req_id}] 作者搜索超时: {name}")
        raise HTTPException(status_code=504, detail="搜索超时，请重试")
    except Exception as e:
        logger.error(f"[{req_id}] 作者搜索失败: {e}")
        raise HTTPException(status_code=500, detail=f"作者搜索失败: {str(e)}")


@app.get("/progress")
async def list_progress_tasks():
    """下载任务列表：排队中 / 下载中 / 转换中 / 已完成 / 失败，用于下载中心展示与重试"""
    tasks = task_manager.list_tasks()
    active = [t for t in tasks if t.get("status") in ("downloading", "converting")]
    pending = sorted([t for t in tasks if t.get("status") == "pending"],
                     key=lambda t: t.get("created_at") or "")
    for idx, t in enumerate(pending):
        t["queue_position"] = len(active) + idx + 1
    fields = ("id", "url", "title", "status", "progress", "message",
              "filename", "error", "created_at", "queue_position")
    return {"tasks": [{k: t.get(k) for k in fields} for t in tasks]}


@app.delete("/progress/{task_id}")
async def delete_progress_task(task_id: str):
    """清除已结束（完成/失败）的任务记录"""
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.get("status") not in ("complete", "error"):
        raise HTTPException(status_code=409, detail="任务尚未结束，无法清除")
    task_manager.remove_task(task_id)
    return {"message": "已清除"}


@app.get("/progress/{task_id}")
async def get_progress(task_id: str, request: Request = None):
    """
    SSE 端点 - 推送下载进度

    Args:
        task_id: 任务ID
        request: 请求对象

    Yields:
        JSON 格式的进度数据
    """
    client_ip = request.client.host if request else "unknown"
    logger.info(f"[{task_id}] 进度查询请求, 客户端: {client_ip}")

    async def event_generator():
        last_progress = -1
        check_count = 0
        max_checks = 300  # 最多等待 5 分钟 (300 * 1s)

        while check_count < max_checks:
            task = task_manager.get_task(task_id)

            if not task:
                yield "data: {\"error\": \"任务不存在\"}\n\n"
                break

            status = task.get('status', '')

            # 只有进度变化时才发送，避免前端接收过多重复数据
            current_progress = task.get('progress', 0)
            if current_progress != last_progress or status in ['complete', 'error']:
                last_progress = current_progress

                data = {
                    "status": status,
                    "progress": task.get('progress', 0),
                    "message": task.get('message', ''),
                    "filename": task.get('filename'),
                    "error": task.get('error'),
                }
                yield f"data: {json.dumps(data)}\n\n"

            # 如果任务完成或出错，发送完成后退出
            # 任务保留在 task_manager 中供下载中心展示/重试（TTL 自动清理）
            if status in ['complete', 'error']:
                break

            await asyncio.sleep(1)
            check_count += 1

        # 超时
        if check_count >= max_checks:
            yield "data: {\"status\": \"error\", \"message\": \"任务超时\"}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


def _parse_range(range_header: str, file_size: int) -> tuple:
    """解析单区间 HTTP Range 头（仅支持 bytes 单位）。

    Returns:
        (start, end) 闭区间；无法解析时返回 (None, None)
        调用方需自行判断 start >= file_size 的越界情形（尾部请求 start 可能等于 size）
    """
    m = re.match(r'^\s*bytes=(\d*)-(\d*)\s*$', range_header or '')
    if not m:
        return None, None

    raw_start, raw_end = m.group(1), m.group(2)

    # bytes=-N：取末尾 N 字节
    if not raw_start:
        if not raw_end:
            return None, None
        suffix_len = int(raw_end)
        if suffix_len == 0:
            return None, None
        start = max(0, file_size - suffix_len)
        return start, file_size - 1

    start = int(raw_start)
    if start >= file_size:
        # 起点越界：返回哨兵值，交由调用方回 416（不能夹取，否则会退化成 200 全量）
        return start, start

    end = int(raw_end) if raw_end else file_size - 1
    if end < start:
        return None, None
    return start, min(end, file_size - 1)


@app.get("/download/{filename}")
async def download_file(filename: str, request: Request = None):
    """
    下载完成的音频文件 / 在线播放音频

    Args:
        filename: 文件名
        request: 请求对象

    Returns:
        文件流
    """
    client_ip = request.client.host if request else "unknown"
    range_header = request.headers.get("Range", None)

    # 安全检查：防止路径遍历攻击
    # 只替换真正的路径遍历 ..（后面跟 / 或 \），保留正常的文件名
    import re
    filename = re.sub(r'\.\.[/\\]', '', filename)  # 移除 ../ 或 ..\
    filename = filename.replace("/", "").replace("\\", "")

    file_path = DOWNLOADS_DIR / filename

    if not file_path.exists():
        logger.warning(f"[{filename}] 文件不存在, 客户端: {client_ip}")
        raise HTTPException(status_code=404, detail="文件不存在")

    # 经由 nginx 访问时，校验通过后交给内部 location /_audio/ 直出：
    # nginx sendfile + 原生 Range 处理，不再经过 Python 事件循环逐块搬运
    # （大文件在 2Mbps 出口上浏览器会整段预取，后端单线程会被拖慢后续切歌/拖动）
    if request and (request.headers.get("x-real-ip") or request.headers.get("x-forwarded-prefix")):
        return Response(
            status_code=200,
            headers={"X-Accel-Redirect": "/_audio/" + quote(filename, safe="")},
        )

    # 获取文件大小
    file_size = file_path.stat().st_size

    # m4a 容器是 mp4，浏览器需要准确的 Content-Type 才能正确解码
    media_type = "audio/mp4" if file_path.suffix.lower() in (".m4a", ".m4s") else "audio/mpeg"
    base_headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        "Accept-Ranges": "bytes",
    }

    # ---- Range 请求：让播放器拖动进度条时只取需要的字节，而不是整个文件 ----
    if range_header:
        start, end = _parse_range(range_header, file_size)

        if start is None:
            # Range 不合法（格式错误 / 多区间）→ 退回 200 全量
            logger.info(f"[{filename}] 🎵 在线播放请求, Range 无法解析: {range_header[:50]}")
        elif start >= file_size:
            # 起点越界，无法满足 → 416
            logger.warning(f"[{filename}] Range 越界: {range_header[:50]}, size={file_size}")
            return Response(
                status_code=416,
                headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
            )
        else:
            length = end - start + 1
            logger.info(
                f"[{filename}] 🎵 在线播放请求, 客户端: {client_ip}, "
                f"Range: bytes={start}-{end} ({length / 1024:.1f} KB / {file_size / 1024 / 1024:.2f} MB)"
            )

            def iter_range():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            return StreamingResponse(
                iter_range(),
                status_code=206,
                media_type=media_type,
                headers={
                    **base_headers,
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(length),
                },
            )

    else:
        logger.info(f"[{filename}] 📥 文件下载请求, 客户端: {client_ip}, 大小: {file_size / 1024 / 1024:.2f} MB")

    def iter_file():
        with open(file_path, "rb") as f:
            while chunk := f.read(8192):
                yield chunk

    return StreamingResponse(
        iter_file(),
        media_type=media_type,
        headers={
            **base_headers,
            "Content-Length": str(file_size),
        }
    )


@app.get("/files")
async def list_files(request: Request = None):
    """列出已下载的文件"""
    client_ip = request.client.host if request else "unknown"
    logger.info(f"[/files] 文件列表请求, 客户端: {client_ip}")

    files = []
    # 只列 mp3：m4a 是 yt-dlp 下载、FFmpeg 转码期间的中间产物，
    # 转码完成后即被删除，不应作为歌曲出现在列表里。
    # （转码中的 mp3 是半成品但可播放，按需求保留展示。）
    for f in (x for x in DOWNLOADS_DIR.iterdir()
              if x.is_file() and x.suffix.lower() == ".mp3"):
        # 检查是否有对应的封面
        cover_name = f.stem + "_cover.jpg"
        cover_path = COVERS_DIR / cover_name
        has_cover = cover_path.exists()

        # 没有匹配封面时使用默认封面
        if not has_cover:
            cover_name = "default_cover.jpg"
            cover_path = COVERS_DIR / cover_name
        cover_ver = int(cover_path.stat().st_mtime) if cover_path.exists() else 0

        # 检查是否有歌词
        has_lyrics = (DOWNLOADS_DIR / (f.stem + ".lrc")).exists()

        files.append({
            "name": f.name,
            "size": f.stat().st_size,
            "modified": f.stat().st_mtime,
            "cover": f"/covers/{cover_name}?v={cover_ver}",
            "has_lyrics": has_lyrics,
        })
    # 按修改时间排序，最新的在前
    files.sort(key=lambda x: x['modified'], reverse=True)

    # 应用用户自定义顺序：已排过的按记录顺序，新下载（未记录）的仍按时间排在最前
    order = load_order()
    if order:
        by_name = {f['name']: f for f in files}
        seen = set()
        ordered = []
        for n in order:
            if n in by_name and n not in seen:
                ordered.append(by_name[n])
                seen.add(n)
        files = [f for f in files if f['name'] not in seen] + ordered

    logger.info(f"[/files] 返回 {len(files)} 个文件")
    return {"files": files}


@app.put("/order")
async def update_order(songs: str = Form(...)):
    """保存曲库自定义排序；只接受当前存在的 mp3 文件名"""
    try:
        names = json.loads(songs)
    except Exception:
        raise HTTPException(status_code=400, detail="无效的排序数据")
    if not isinstance(names, list) or not all(isinstance(x, str) for x in names):
        raise HTTPException(status_code=400, detail="无效的排序数据")
    try:
        existing = {f.name for f in DOWNLOADS_DIR.iterdir()
                    if f.is_file() and f.suffix.lower() == ".mp3"}
    except OSError:
        existing = set()
    clean = []
    seen = set()
    for n in names:
        if n in existing and n not in seen:
            seen.add(n)
            clean.append(n)
    save_order(clean)
    logger.info(f"[/order] 保存曲库排序: {len(clean)} 首")
    return {"order": clean}


@app.get("/video/pages/{bvid}")
async def get_video_pages(bvid: str, request: Request = None):
    """
    获取分集视频的分集列表

    Args:
        bvid: 视频 BV 号
        request: 请求对象

    Returns:
        {"pages": [{"page": 1, "part": "分集名", "cid": 123, "duration": 60}, ...]}
    """
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from downloader import downloader

    client_ip = request.client.host if request else "unknown"
    req_id = str(uuid.uuid4())[:8]

    # 安全检查
    bvid = re.sub(r'[^0-9A-Za-z]', '', bvid)

    try:
        loop = asyncio.get_event_loop()
        info = await loop.run_in_executor(
            None, downloader._fetch_info_via_api, f"https://www.bilibili.com/video/{bvid}"
        )
        # 重新调 view API 拿完整分集列表
        import urllib.request as _u
        api = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
        req = _u.Request(api, headers=downloader._api_headers())
        with _u.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode())

        if data.get("code") != 0:
            raise Exception(data.get("message", "API 错误"))

        pages = data["data"].get("pages") or []
        result = [{
            "page": p.get("page", i + 1),
            "part": p.get("part", ""),
            "cid": p.get("cid", 0),
            "duration": p.get("duration", 0),
        } for i, p in enumerate(pages)]

        logger.info(f"[{req_id}] {bvid} 分集列表: {len(result)} 集")
        return {"pages": result}

    except Exception as e:
        logger.error(f"[{req_id}] 获取分集失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取分集失败: {str(e)[:80]}")


@app.get("/lyrics/{filename}")
async def get_lyrics(filename: str, request: Request = None):
    """
    获取歌曲的 LRC 歌词

    Args:
        filename: 音频文件名
        request: 请求对象

    Returns:
        {"lyrics": LRC文本或null}
    """
    client_ip = request.client.host if request else "unknown"
    req_id = str(uuid.uuid4())[:8]

    # 安全检查：防止路径遍历攻击
    filename = re.sub(r'\.\.[/\\]', '', filename)
    filename = filename.replace("/", "").replace("\\", "")

    lrc_path = DOWNLOADS_DIR / (Path(filename).stem + ".lrc")
    if not lrc_path.exists():
        logger.info(f"[{req_id}] 歌词不存在: {filename}, 客户端: {client_ip}")
        return {"lyrics": None}

    try:
        lyrics = lrc_path.read_text(encoding='utf-8')
    except Exception as e:
        logger.warning(f"[{req_id}] 读取歌词失败: {lrc_path.name}: {e}")
        return {"lyrics": None}

    logger.info(f"[{req_id}] 歌词返回: {lrc_path.name}, 客户端: {client_ip}")
    return {"lyrics": lyrics}


@app.post("/lyrics/generate/{filename}")
async def generate_lyrics(filename: str, request: Request = None):
    """
    手动触发 ASR 转写歌词（下载时不自动执行，由用户点击按钮触发）

    Args:
        filename: 音频文件名
        request: 请求对象

    Returns:
        {"success": bool, "lyrics": str 或 None, "message": str}
    """
    client_ip = request.client.host if request else "unknown"
    req_id = str(uuid.uuid4())[:8]

    # 安全检查
    filename = re.sub(r'\.\.[/\\]', '', filename)
    filename = filename.replace("/", "").replace("\\", "")

    audio_path = DOWNLOADS_DIR / filename
    if not audio_path.exists():
        raise HTTPException(status_code=404, detail="音频文件不存在")

    lrc_path = DOWNLOADS_DIR / (audio_path.stem + ".lrc")

    logger.info(f"[{req_id}] 手动 ASR 转写: {filename}, 客户端: {client_ip}")

    try:
        # 在线程池中执行，避免阻塞事件循环（ASR 可能耗时数秒）
        loop = asyncio.get_event_loop()
        lrc = await loop.run_in_executor(
            None, downloader.fetch_lyrics, audio_path.stem, "", audio_path
        )
        if lrc:
            lrc_path.write_text(lrc, encoding='utf-8')
            logger.info(f"[{req_id}] ✅ ASR 转写成功: {len(lrc)} 字符")
            return {"success": True, "lyrics": lrc, "message": "歌词已生成"}
        else:
            logger.warning(f"[{req_id}] ASR 未返回结果")
            return {"success": False, "lyrics": None, "message": "未识别到歌词"}
    except Exception as e:
        logger.error(f"[{req_id}] ASR 转写失败: {e}")
        return {"success": False, "lyrics": None, "message": f"转写失败: {str(e)[:80]}"}


@app.delete("/lyrics/{filename}")
async def delete_lyrics(filename: str, request: Request = None):
    """清空指定音频的歌词文件（.lrc）"""
    clean = re.sub(r'\.\.[/\\]', '', filename or '')
    clean = clean.replace("/", "").replace("\\", "")
    stem = Path(clean).stem
    lrc_path = DOWNLOADS_DIR / (stem + ".lrc")
    removed = False
    if lrc_path.exists():
        lrc_path.unlink()
        removed = True
    logger.info(f"[lyrics] 清空歌词: {stem}.lrc removed={removed}")
    return {"success": True, "removed": removed, "message": "歌词已清空" if removed else "没有歌词可清空"}


@app.delete("/files/{filename}")
async def delete_file(filename: str, request: Request = None):
    """删除文件"""
    client_ip = request.client.host if request else "unknown"

    # FastAPI 已经自动解码了 URL 参数，不要重复解码
    # 否则会导致双重解码破坏中文字符
    # 安全检查：防止路径遍历攻击，只移除真正的 ../
    import re
    filename = re.sub(r'\.\.[/\\]', '', filename)
    filename = filename.replace("/", "").replace("\\", "")
    file_path = DOWNLOADS_DIR / filename

    logger.info(f"[{filename}] 删除文件请求, 客户端: {client_ip}")

    # 如果精确匹配找不到，尝试模糊匹配（处理省略号、编码问题等）
    if not file_path.exists():
        # 获取所有文件，尝试匹配（与 /files 一致：仅 mp3）
        all_files = [x for x in DOWNLOADS_DIR.iterdir()
                     if x.is_file() and x.suffix.lower() == ".mp3"]
        matched_file = None

        # 尝试多种匹配方式
        for f in all_files:
            # 1. 精确匹配
            if f.name == filename:
                matched_file = f
                break
            # 2. 只比较名称部分（不含扩展名）
            if f.stem == Path(filename).stem:
                matched_file = f
                logger.info(f"[{filename}] 模糊匹配成功 (stem): {f.name}")
                break
            # 3. 名称包含关系
            if filename in f.name or f.name in filename:
                matched_file = f
                logger.info(f"[{filename}] 模糊匹配成功 (contains): {f.name}")
                break
            # 4. 处理特殊字符变体
            stem = Path(filename).stem
            if stem in f.stem or f.stem in stem:
                matched_file = f
                logger.info(f"[{filename}] 模糊匹配成功 (stem contains): {f.name}")
                break

        if matched_file:
            file_path = matched_file
            filename = matched_file.name
            logger.info(f"[{filename}] 使用匹配的文件路径: {file_path}")

    if not file_path.exists():
        logger.warning(f"[{filename}] 删除失败: 文件不存在")
        raise HTTPException(status_code=404, detail=f"文件不存在: {filename}")

    # 同时删除对应的封面图片
    cover_name = Path(filename).stem + "_cover.jpg"
    cover_path = COVERS_DIR / cover_name
    if cover_path.exists():
        cover_path.unlink()
        logger.info(f"[{filename}] 封面已删除: {cover_name}")

    # 同时删除对应的歌词文件
    lrc_name = Path(filename).stem + ".lrc"
    lrc_path = DOWNLOADS_DIR / lrc_name
    if lrc_path.exists():
        lrc_path.unlink()
        logger.info(f"[{filename}] 歌词已删除: {lrc_name}")

    file_path.unlink()
    logger.info(f"[{filename}] 文件已删除")

    # 清理所有歌单中对已删除文件的引用，避免歌单计数（4 首）与可显示歌曲（3 首）不一致
    try:
        _playlists = load_playlists()
        _changed = False
        for _p in _playlists:
            _songs = _p.get("songs") or []
            if filename in _songs:
                _p["songs"] = [x for x in _songs if x != filename]
                _changed = True
        if _changed:
            save_playlists(_playlists)
            logger.info(f"[{filename}] 已从相关歌单中移除")
    except Exception as e:
        logger.warning(f"[{filename}] 清理歌单引用失败: {e}")

    # 同步清理自定义排序中的记录
    try:
        _order = load_order()
        if filename in _order:
            save_order([x for x in _order if x != filename])
    except Exception:
        pass

    return {"message": "文件已删除"}


# ========== 歌单管理接口 ==========

PLAYLISTS_FILE = BASE_DIR / "playlists.json"
ORDER_FILE = BASE_DIR / "order.json"


def load_order() -> list:
    """曲库自定义排序（文件名列表）；未记录的文件按默认规则排在最前"""
    if ORDER_FILE.exists():
        try:
            data = json.loads(ORDER_FILE.read_text(encoding='utf-8'))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, str)]
        except Exception:
            pass
    return []


def save_order(names: list):
    ORDER_FILE.write_text(json.dumps(names, ensure_ascii=False, indent=2), encoding='utf-8')


def load_playlists() -> list:
    """从文件加载歌单数据"""
    if PLAYLISTS_FILE.exists():
        try:
            return json.loads(PLAYLISTS_FILE.read_text(encoding='utf-8'))
        except:
            return []
    return []

def save_playlists(playlists: list):
    """保存歌单数据到文件"""
    PLAYLISTS_FILE.write_text(json.dumps(playlists, ensure_ascii=False, indent=2), encoding='utf-8')

def prune_missing_songs(playlists: list) -> list:
    """移除歌单里已不存在的 mp3 引用，返回清理后的列表"""
    try:
        existing = {f.name for f in DOWNLOADS_DIR.iterdir()
                    if f.is_file() and f.suffix.lower() == ".mp3"}
    except OSError:
        return playlists
    changed = False
    for p in playlists:
        songs = p.get("songs")
        if isinstance(songs, list):
            valid = [x for x in songs if x in existing]
            if len(valid) != len(songs):
                p["songs"] = valid
                changed = True
    if changed:
        save_playlists(playlists)
    return playlists

@app.get("/playlists")
async def get_playlists():
    """获取所有歌单"""
    logger.info("[/playlists] 获取歌单列表")
    playlists = prune_missing_songs(load_playlists())
    return {"playlists": playlists}

@app.post("/playlists")
async def create_playlist(name: str = Form(...)):
    """创建新歌单"""
    req_id = str(uuid.uuid4())[:8]
    logger.info(f"[{req_id}] 创建歌单: {name}")

    playlists = load_playlists()
    new_playlist = {
        "id": "playlist_" + str(uuid.uuid4())[:8],
        "name": name,
        "songs": [],
        "createdAt": datetime.now().isoformat()
    }
    playlists.append(new_playlist)
    save_playlists(playlists)

    return {"playlist": new_playlist}

@app.put("/playlists/{playlist_id}")
async def update_playlist(playlist_id: str, name: str = Form(...)):
    """更新歌单名称"""
    req_id = str(uuid.uuid4())[:8]
    logger.info(f"[{req_id}] 更新歌单: {playlist_id} -> {name}")

    playlists = load_playlists()
    for p in playlists:
        if p["id"] == playlist_id:
            p["name"] = name
            save_playlists(playlists)
            return {"playlist": p}

    raise HTTPException(status_code=404, detail="歌单不存在")

@app.delete("/playlists/{playlist_id}")
async def delete_playlist(playlist_id: str):
    """删除歌单"""
    req_id = str(uuid.uuid4())[:8]
    logger.info(f"[{req_id}] 删除歌单: {playlist_id}")

    playlists = load_playlists()
    playlists = [p for p in playlists if p["id"] != playlist_id]
    save_playlists(playlists)

    return {"message": "歌单已删除"}

@app.post("/playlists/{playlist_id}/songs")
async def add_songs_to_playlist(playlist_id: str, songs: str = Form(...)):
    """添加歌曲到歌单"""
    req_id = str(uuid.uuid4())[:8]
    logger.info(f"[{req_id}] 添加歌曲到歌单: {playlist_id}")

    import json
    song_list = json.loads(songs)

    playlists = load_playlists()
    for p in playlists:
        if p["id"] == playlist_id:
            for song in song_list:
                if song not in p["songs"]:
                    p["songs"].append(song)
            save_playlists(playlists)
            return {"playlist": p}

    raise HTTPException(status_code=404, detail="歌单不存在")

@app.put("/playlists/{playlist_id}/songs")
async def reorder_playlist_songs(playlist_id: str, songs: str = Form(...)):
    """调整歌单内歌曲顺序（必须是原歌曲集合的一个排列）"""
    try:
        order = json.loads(songs)
    except Exception:
        raise HTTPException(status_code=400, detail="无效的排序数据")
    if not isinstance(order, list) or not all(isinstance(x, str) for x in order):
        raise HTTPException(status_code=400, detail="无效的排序数据")

    playlists = load_playlists()
    for p in playlists:
        if p["id"] == playlist_id:
            current = list(p.get("songs") or [])
            if len(order) == len(current) and set(order) == set(current):
                p["songs"] = order
                save_playlists(playlists)
                logger.info(f"[{playlist_id}] 调整歌单顺序: {len(order)} 首")
                return {"playlist": p}
            raise HTTPException(status_code=400, detail="歌单歌曲不一致，请刷新后重试")

    raise HTTPException(status_code=404, detail="歌单不存在")

@app.delete("/playlists/{playlist_id}/songs")
async def remove_song_from_playlist(playlist_id: str, song: str = Form(...)):
    """从歌单移除歌曲"""
    req_id = str(uuid.uuid4())[:8]
    logger.info(f"[{req_id}] 从歌单移除歌曲: {playlist_id} - {song}")

    playlists = load_playlists()
    for p in playlists:
        if p["id"] == playlist_id:
            if song in p["songs"]:
                p["songs"].remove(song)
            save_playlists(playlists)
            return {"playlist": p}

    raise HTTPException(status_code=404, detail="歌单不存在")


# ========== 歌曲分享（公开链接，单曲） ==========

SHARES_FILE = BASE_DIR / "shares.json"
_SHARES_LOCK = threading.Lock()


def _load_shares() -> dict:
    try:
        data = json.loads(SHARES_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_shares(shares: dict) -> None:
    tmp = SHARES_FILE.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(shares, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(SHARES_FILE)


def _safe_share_filename(filename: str) -> str:
    name = re.sub(r'\.\.[/\\]', '', filename or '')
    return name.replace('/', '').replace('\\', '')


SHARE_TTL_DAYS = 7
SHARE_TTL_SECONDS = SHARE_TTL_DAYS * 86400


def _share_expiry_ts(entry: dict):
    """返回过期时间戳；None 表示永久有效"""
    if not isinstance(entry, dict):
        return 0
    if entry.get('permanent'):
        return None
    exp = entry.get('expiresAt')
    if isinstance(exp, (int, float)):
        return float(exp)
    # 兼容旧数据：createdAt/createdTs + 7 天
    created = entry.get('createdTs')
    if isinstance(created, (int, float)):
        return float(created) + SHARE_TTL_SECONDS
    created_iso = entry.get('createdAt')
    if created_iso:
        try:
            return datetime.fromisoformat(str(created_iso)).timestamp() + SHARE_TTL_SECONDS
        except Exception:
            pass
    return time.time() + SHARE_TTL_SECONDS


def _prune_shares(shares: dict) -> dict:
    now = time.time()
    out = {}
    for t, v in (shares or {}).items():
        if not isinstance(v, dict):
            continue
        exp = _share_expiry_ts(v)
        if exp is None or exp > now:
            out[t] = v
    return out


def _share_lookup(token: str):
    """查询分享 token：status = ok / expired / missing，返回 (status, entry, filename, path)"""
    if not token or not re.fullmatch(r'[A-Za-z0-9_-]{4,64}', token):
        return 'missing', None, '', None
    with _SHARES_LOCK:
        entry = _load_shares().get(token)
    if not isinstance(entry, dict):
        return 'missing', None, '', None
    filename = _safe_share_filename(str(entry.get('filename') or ''))
    if not filename or not filename.lower().endswith('.mp3'):
        return 'missing', entry, '', None
    path = DOWNLOADS_DIR / filename
    if not path.exists() or not path.is_file():
        return 'missing', entry, filename, None
    exp = _share_expiry_ts(entry)
    if exp is not None and time.time() >= exp:
        return 'expired', entry, filename, None
    return 'ok', entry, filename, path


@app.post("/api/share")
async def create_share(filename: str = Form(...), permanent: bool = Form(False),
                       request: Request = None):
    """为指定歌曲生成（或复用）分享 token；默认 7 天有效，permanent=true 永久有效"""
    clean = _safe_share_filename(filename)
    file_path = DOWNLOADS_DIR / clean
    if not clean or file_path.suffix.lower() != ".mp3" or not file_path.exists():
        raise HTTPException(status_code=404, detail="音频文件不存在")

    now = time.time()
    expires_at = None if permanent else now + SHARE_TTL_SECONDS
    with _SHARES_LOCK:
        shares = _prune_shares(_load_shares())
        token = None
        # 同一首歌、同有效期模式复用 token；7 天链接重新计时
        for t, v in shares.items():
            if not isinstance(v, dict) or v.get('filename') != clean:
                continue
            if bool(v.get('permanent')) == bool(permanent):
                token = t
                if not permanent:
                    v['createdTs'] = now
                    v['createdAt'] = datetime.now().isoformat()
                    v['expiresAt'] = expires_at
                break
        if not token:
            token = secrets.token_urlsafe(9)
            while token in shares:
                token = secrets.token_urlsafe(9)
            shares[token] = {
                "filename": clean,
                "createdAt": datetime.now().isoformat(),
                "createdTs": now,
                "permanent": bool(permanent),
                "expiresAt": expires_at,
            }
        _save_shares(shares)

    logger.info(f"[share] 生成分享链接: {clean} -> {token} ({'永久' if permanent else '7天'})")
    return {
        "token": token,
        "filename": clean,
        "permanent": bool(permanent),
        "expiresAt": expires_at,
        "validDays": None if permanent else SHARE_TTL_DAYS,
    }


def _share_invalid_page(message: str = "分享链接已失效") -> str:
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="theme-color" content="#080c14"><title>{html.escape(message)} · 千千静听</title>
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#080c14;color:#e9effa;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
.box{{max-width:360px;padding:32px 24px;text-align:center}}
h1{{font-family:"Songti SC","STSong","Noto Serif SC",Georgia,serif;font-size:22px;margin:0 0 10px}}
p{{color:#7f8ca6;font-size:13.5px;line-height:1.7;margin:0}}
</style></head><body><div class="box"><h1>{html.escape(message)}</h1>
<p>该分享链接不存在，或歌曲已被删除。</p></div></body></html>"""


def _share_page_html(token: str, filename: str) -> str:
    stem = Path(filename).stem
    title = html.escape(stem)
    qtoken = quote(token, safe='')
    page = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#080c14">
<title>__TITLE__ · 千千静听</title>
<style>
:root{--bg:#080c14;--surface:#0f1522;--surface2:#151e2e;--line:#222e44;--line2:#354462;--text:#e9effa;--text2:#b6c2d9;--muted:#7f8ca6;--gold:#f2c46d;--gold2:#ffd98f;color-scheme:dark}
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;background:var(--bg);background-image:radial-gradient(600px 380px at 50% -10%,rgba(242,196,109,.10),transparent 65%),radial-gradient(500px 380px at 100% 100%,rgba(96,130,255,.08),transparent 60%);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;display:flex;align-items:center;justify-content:center;padding:24px 16px;min-height:100dvh}
.card{width:min(420px,100%);background:rgba(15,21,34,.86);border:1px solid var(--line);border-radius:24px;padding:24px 24px 26px;text-align:center;box-shadow:0 24px 70px rgba(0,0,0,.45);backdrop-filter:blur(12px)}
.brand{display:inline-flex;align-items:center;gap:7px;color:var(--muted);font-size:12px;letter-spacing:.08em;margin-bottom:18px}
.brand i{width:8px;height:8px;border-radius:50%;background:var(--gold);box-shadow:0 0 10px rgba(242,196,109,.6);display:inline-block}
.cover{width:220px;height:220px;margin:0 auto 18px;border-radius:18px;overflow:hidden;background:var(--surface2);border:1px solid var(--line2);box-shadow:0 14px 40px rgba(0,0,0,.45);display:grid;place-items:center;position:relative}
.cover img{width:100%;height:100%;object-fit:cover;display:block}
.cover .fallback{font-size:52px;color:var(--muted);display:none}
.cover.no-cover img{display:none}
.cover.no-cover .fallback{display:block}
h1{font-family:"Songti SC","STSong","Noto Serif SC","Source Han Serif SC",Georgia,serif;font-size:21px;line-height:1.4;font-weight:700;margin-bottom:6px;word-break:break-word}
.sub{color:var(--muted);font-size:12.5px;margin-bottom:20px}
audio{display:none}
.progress-row{display:flex;align-items:center;gap:10px;margin-bottom:16px}
.progress-row span{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;color:var(--muted);width:36px;text-align:center;flex:0 0 auto}
#seek{-webkit-appearance:none;appearance:none;flex:1;height:4px;border-radius:99px;background:linear-gradient(to right,var(--gold) 0%,var(--gold) var(--val,0%),var(--line2) var(--val,0%),var(--line2) 100%);outline:none;cursor:pointer}
#seek::-webkit-slider-thumb{-webkit-appearance:none;width:12px;height:12px;border-radius:50%;background:var(--text);border:2px solid var(--gold);cursor:pointer}
#seek::-moz-range-thumb{width:10px;height:10px;border-radius:50%;background:var(--text);border:2px solid var(--gold)}
.controls{display:flex;align-items:center;justify-content:center;gap:18px}
.play{width:58px;height:58px;border-radius:50%;border:none;background:var(--gold);color:#12100b;display:grid;place-items:center;cursor:pointer;box-shadow:0 8px 24px rgba(242,196,109,.22);transition:background .15s,transform .1s}
.play:hover{background:var(--gold2)}
.play:active{transform:scale(.96)}
.play svg{width:24px;height:24px}
.play .icon-pause{display:none}
.play.playing .icon-play{display:none}
.play.playing .icon-pause{display:block}
.download{color:var(--text2);font-size:12.5px;text-decoration:none;border-bottom:1px dashed var(--line2);padding-bottom:1px}
.download:hover{color:var(--gold2);border-color:var(--gold)}
.hint{margin-top:16px;color:var(--muted);font-size:11.5px}
</style>
</head>
<body>
<main class="card">
  <div class="brand"><i></i>千千静听 · 分享</div>
  <div class="cover" id="coverWrap">
    <img src="cover/__TOKEN__" alt="封面" onerror="document.getElementById('coverWrap').classList.add('no-cover');this.remove()">
    <span class="fallback">♪</span>
  </div>
  <h1>__TITLE__</h1>
  <p class="sub">来自 Bilibili 音频收藏</p>
  <audio id="audio" src="audio/__TOKEN__" preload="metadata"></audio>
  <div class="progress-row">
    <span id="cur">0:00</span>
    <input id="seek" type="range" min="0" max="100" value="0" step="0.1" aria-label="播放进度">
    <span id="dur">0:00</span>
  </div>
  <div class="controls">
    <button class="play" id="playBtn" type="button" aria-label="播放">
      <svg class="icon-play" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>
      <svg class="icon-pause" viewBox="0 0 24 24" fill="currentColor"><path d="M6.5 5H10v14H6.5zM14 5h3.5v14H14z"/></svg>
    </button>
    <a class="download" id="downloadLink" href="audio/__TOKEN__" download>下载音频</a>
  </div>
  <p class="hint" id="hint">点击播放按钮直接收听</p>
</main>
<script>
(function(){
  var audio=document.getElementById('audio'),playBtn=document.getElementById('playBtn'),
      seek=document.getElementById('seek'),cur=document.getElementById('cur'),dur=document.getElementById('dur'),
      hint=document.getElementById('hint');
  var seeking=false;
  function fmt(s){ if(!isFinite(s)||s<0) s=0; var m=Math.floor(s/60),x=Math.floor(s%60); return m+':'+(x<10?'0':'')+x; }
  function sync(){ playBtn.classList.toggle('playing', !audio.paused); }
  function fill(){ var max=parseFloat(seek.max)||0,val=parseFloat(seek.value)||0; seek.style.setProperty('--val',(max>0?Math.min(100,val/max*100):0).toFixed(2)+'%'); }
  playBtn.addEventListener('click',function(){
    if(audio.paused){ audio.play().catch(function(e){ hint.textContent='播放失败：'+(e.message||'请重试'); }); }
    else audio.pause();
  });
  audio.addEventListener('play',sync); audio.addEventListener('pause',sync); audio.addEventListener('ended',sync);
  audio.addEventListener('loadedmetadata',function(){ seek.max=audio.duration||100; dur.textContent=fmt(audio.duration); fill(); });
  audio.addEventListener('timeupdate',function(){ if(!seeking){ seek.value=audio.currentTime; cur.textContent=fmt(audio.currentTime); fill(); } });
  seek.addEventListener('input',function(){ seeking=true; cur.textContent=fmt(seek.value); fill(); });
  seek.addEventListener('change',function(){ audio.currentTime=parseFloat(seek.value)||0; seeking=false; });
  audio.addEventListener('error',function(){ hint.textContent='音频加载失败，链接可能已失效'; });
  // 音频元数据就绪后自动尝试播放（浏览器阻止自动播放时等待用户点击）
  audio.addEventListener('canplay',function(){ audio.play().catch(function(){}); },{once:true});
})();
</script>
</body>
</html>"""
    return (page.replace('__TITLE__', title).replace('__TOKEN__', qtoken))


@app.get("/share/{token}")
async def share_page(token: str):
    status, _entry, filename, _path = _share_lookup(token)
    if status == 'expired':
        return HTMLResponse(_share_invalid_page("分享链接已过期"), status_code=410,
                            headers={"Cache-Control": "no-store"})
    if status != 'ok':
        return HTMLResponse(_share_invalid_page(), status_code=404,
                            headers={"Cache-Control": "no-store"})
    return HTMLResponse(_share_page_html(token, filename),
                        headers={"Cache-Control": "no-store",
                                 "X-Robots-Tag": "noindex, nofollow"})


@app.get("/share/cover/{token}")
async def share_cover(token: str):
    status, _entry, filename, _path = _share_lookup(token)
    if status == 'expired':
        raise HTTPException(status_code=410, detail="分享链接已过期")
    if status != 'ok':
        raise HTTPException(status_code=404, detail="分享不存在")
    cover_path = COVERS_DIR / (Path(filename).stem + "_cover.jpg")
    if not cover_path.exists():
        cover_path = COVERS_DIR / "default_cover.jpg"
    if not cover_path.exists():
        raise HTTPException(status_code=404, detail="封面不存在")
    return Response(content=cover_path.read_bytes(), media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/share/audio/{token}")
async def share_audio(token: str, request: Request):
    status, _entry, filename, file_path = _share_lookup(token)
    if status == 'expired':
        raise HTTPException(status_code=410, detail="分享链接已过期")
    if status != 'ok' or file_path is None:
        raise HTTPException(status_code=404, detail="分享不存在")
    file_size = file_path.stat().st_size
    if request.headers.get("x-real-ip") or request.headers.get("x-forwarded-prefix"):
        return Response(
            status_code=200,
            headers={"X-Accel-Redirect": "/_audio/" + quote(filename, safe="")},
        )
    range_header = request.headers.get("Range")
    base_headers = {
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=3600",
    }
    if range_header:
        start, end = _parse_range(range_header, file_size)
        if start is not None and start >= file_size:
            return Response(status_code=416,
                            headers={**base_headers, "Content-Range": f"bytes */{file_size}"})
        if start is not None:
            length = end - start + 1

            def iter_range():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            return StreamingResponse(iter_range(), status_code=206, media_type="audio/mpeg",
                                     headers={**base_headers,
                                              "Content-Range": f"bytes {start}-{end}/{file_size}",
                                              "Content-Length": str(length)})

    def iter_all():
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                yield chunk

    return StreamingResponse(iter_all(), media_type="audio/mpeg",
                             headers={**base_headers, "Content-Length": str(file_size)})


if __name__ == "__main__":
    import uvicorn
    logger.info(f"服务启动，日志目录: {LOG_DIR}")
    uvicorn.run(app, host="127.0.0.1", port=8000)