"""
Bilibili视频音频下载核心模块
"""

import os
import re
import base64
import uuid
import json
import logging
import threading
import urllib.request
import urllib.error
from typing import Dict, Any, Optional
from pathlib import Path
from datetime import datetime, timedelta
from urllib.parse import urlencode

import yt_dlp

# yt-dlp 下载 bestaudio 可能产出的容器格式
AUDIO_EXTS = {'.m4a', '.mp3', '.m4s', '.aac', '.opus', '.wav', '.flac', '.webm'}

# 配置日志 - 继承 main.py 的配置
logger = logging.getLogger(__name__)


class TaskManager:
    """下载任务管理器"""

    # 任务在内存中的最长保留时间。任务只用于给前端推送进度，
    # 超过该时间即使仍在运行也不再被查询到（前端已有 5 分钟 SSE 超时兜底）。
    TTL_SECONDS = 3600

    def __init__(self):
        self._tasks: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def create_task(self) -> str:
        """创建新任务"""
        task_id = str(uuid.uuid4())
        with self._lock:
            self._prune_locked()
            self._tasks[task_id] = {
                "id": task_id,
                "status": "pending",
                "progress": 0,
                "message": "等待开始",
                "filename": None,
                "error": None,
                "created_at": datetime.now().isoformat(),
            }
        return task_id

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取任务状态"""
        with self._lock:
            return self._tasks.get(task_id, {}).copy()

    def update_task(self, task_id: str, **kwargs):
        """更新任务状态"""
        with self._lock:
            if task_id in self._tasks:
                self._tasks[task_id].update(kwargs)

    def remove_task(self, task_id: str):
        """移除任务"""
        with self._lock:
            self._tasks.pop(task_id, None)

    def _prune_locked(self):
        """清除过期任务（调用方须已持有 _lock）"""
        cutoff = datetime.now() - timedelta(seconds=self.TTL_SECONDS)
        stale = [tid for tid, t in self._tasks.items()
                 if datetime.fromisoformat(t["created_at"]) < cutoff]
        for tid in stale:
            self._tasks.pop(tid, None)
        if stale:
            logger.info(f"清理过期下载任务: {len(stale)} 个")

    def task_count(self) -> int:
        """当前驻留的任务数（便于排查）"""
        with self._lock:
            return len(self._tasks)


# 全局任务管理器
task_manager = TaskManager()


class Downloader:
    """音频下载器"""

    def __init__(self, download_dir: str = "downloads"):
        # 使用绝对路径
        if not Path(download_dir).is_absolute():
            self.download_dir = Path(__file__).parent / download_dir
        else:
            self.download_dir = Path(download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        # 封面文件夹放在 downloads 目录下
        self.covers_dir = self.download_dir / "covers"
        self.covers_dir.mkdir(parents=True, exist_ok=True)

    # ========== B 站 API 兜底 ==========
    # 当 bilibili.com/video/ 网页被风控（HTTP 412）时，yt-dlp 完全无法工作，
    # 但 api.bilibili.com 往往仍然可用。下面这套流程全程走 API：
    #   view      -> 标题 / 封面 / cid
    #   playurl   -> 音频流直链
    #   下载直链   -> 落地为 m4a，再交给 FFmpeg 转 mp3

    _API_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )

    # B站要求 buvid3 cookie（设备标识），缺失时返回 412。
    # yt-dlp 会自动生成，我们的 API 调用也需要带上。
    _BUVID3 = f"{uuid.uuid4()}infoc"

    @staticmethod
    def _api_headers(referer: str = "https://www.bilibili.com/") -> dict:
        headers = {
            'User-Agent': Downloader._API_UA,
            'Referer': referer,
        }
        sess = os.environ.get('BILI_SESSDATA', '').strip()
        if not sess:
            env_file = Path(__file__).parent.parent / ".env"
            if env_file.exists():
                for line in env_file.read_text(encoding='utf-8').splitlines():
                    line = line.strip()
                    if line.startswith('BILI_SESSDATA='):
                        sess = line.partition('=')[2].strip().strip('"').strip("'")
                        break
        cookies = [f"buvid3={Downloader._BUVID3}"]
        if sess:
            cookies.append(f"SESSDATA={sess}")
        headers['Cookie'] = '; '.join(cookies)
        return headers

    def _fetch_info_via_api(self, url: str) -> dict:
        """通过 x/web-interface/view 获取视频信息，返回 yt-dlp 风格的 dict"""
        m = re.search(r'(BV[0-9A-Za-z]{10})', url) or re.search(r'av(\d+)', url)
        if not m:
            raise Exception("无法从链接中解析 BV/av 号")

        ident = m.group(1)
        param = {"bvid": ident} if ident.startswith("BV") else {"aid": ident}
        api = "https://api.bilibili.com/x/web-interface/view?" + urlencode(param)

        with urllib.request.urlopen(
            urllib.request.Request(api, headers=self._api_headers()), timeout=15
        ) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        if data.get("code") != 0:
            raise Exception(f"B站 API 返回错误: {data.get('message')}")

        d = data["data"]

        # 解析分集参数 ?p=N（从 1 开始），分集视频每集有独立的 cid
        p_match = re.search(r'[?&]p=(\d+)', url)
        pages = d.get('pages') or []
        if p_match and pages:
            p_idx = max(1, int(p_match.group(1))) - 1
            if p_idx < len(pages):
                part = pages[p_idx]
                cid = part.get('cid', d.get('cid'))
                title = d.get('title', 'unknown')
                part_name = part.get('part', '')
                if part_name:
                    title = f"{title} - P{p_idx + 1} {part_name}"
                return {
                    'title': title,
                    'thumbnail': d.get('pic', ''),
                    'duration': part.get('duration', d.get('duration', 0)),
                    'uploader': (d.get('owner') or {}).get('name', 'unknown'),
                    '_aid': d.get('aid'),
                    '_cid': cid,
                    '_bvid': d.get('bvid'),
                    '_part': p_idx + 1,
                }

        return {
            'title': d.get('title', 'unknown'),
            'thumbnail': d.get('pic', ''),
            'duration': d.get('duration', 0),
            'uploader': (d.get('owner') or {}).get('name', 'unknown'),
            '_aid': d.get('aid'),
            '_cid': d.get('cid'),
            '_bvid': d.get('bvid'),
        }

    def _download_audio_via_api(self, info, title, thumbnail_url, uploader, task_id):
        """API 兜底下载：playurl 取音频直链 -> 落盘 m4a -> FFmpeg 转 mp3"""
        import subprocess

        aid, cid = info.get('_aid'), info.get('_cid')
        bvid = info.get('_bvid', '')
        if not aid or not cid:
            raise Exception("API 未返回 aid/cid，无法获取音频流")

        # ---- 取音频直链 ----
        playurl = "https://api.bilibili.com/x/player/playurl?" + urlencode({
            'avid': aid, 'cid': cid, 'qn': 80, 'fnval': 16, 'fourk': 1,
        })
        referer = f"https://www.bilibili.com/video/{bvid}"
        with urllib.request.urlopen(
            urllib.request.Request(playurl, headers=self._api_headers(referer)), timeout=15
        ) as resp:
            pdata = json.loads(resp.read().decode('utf-8'))
        if pdata.get("code") != 0:
            raise Exception(f"播放地址获取失败: {pdata.get('message')}")

        dash = pdata.get("data", {}).get("dash") or {}
        audios = dash.get("audio") or []
        if not audios:
            raise Exception("未获取到音频流（DASH 为空）")
        best = max(audios, key=lambda x: x.get("bandwidth", 0))
        audio_url = best.get("baseUrl") or best.get("base_url")
        logger.info(f"[{task_id}] 音频流 {best.get('id')} {best.get('bandwidth',0)//1000}kbps")

        # ---- 下载到临时 m4a ----
        m4a_path = self.download_dir / f"{title}.m4a"
        task_manager.update_task(task_id, message="正在下载音频(API)...", progress=30)
        logger.info(f"[{task_id}] 下载音频流 -> {m4a_path.name}")
        req = urllib.request.Request(audio_url, headers=self._api_headers(referer))
        with urllib.request.urlopen(req, timeout=120) as resp, open(m4a_path, 'wb') as out:
            total = int(resp.headers.get('Content-Length', 0))
            got = 0
            while chunk := resp.read(65536):
                out.write(chunk)
                got += len(chunk)
                if total:
                    task_manager.update_task(
                        task_id, progress=30 + got / total * 55,
                        message=f"下载中... {got / total * 100:.1f}%"
                    )
        if not m4a_path.exists() or m4a_path.stat().st_size == 0:
            raise Exception("音频流下载为空")

        # ---- 封面 ----
        if thumbnail_url:
            try:
                import urllib.request as _u
                pic = self.covers_dir / f"{title}_cover.jpg"
                with _u.urlopen(_u.Request(thumbnail_url, headers=self._api_headers()),
                                timeout=15) as r:
                    pic.write_bytes(r.read())
            except Exception as e:
                logger.warning(f"[{task_id}] 封面下载失败: {e}")

        # ---- 转 MP3 ----
        mp3_path = self.download_dir / f"{title}.mp3"
        task_manager.update_task(task_id, status='converting', progress=90,
                                 message="正在转换为MP3...")
        logger.info(f"[{task_id}] FFmpeg 转换: {m4a_path.name} -> {mp3_path.name}")
        cmd = ['ffmpeg', '-y', '-i', str(m4a_path), '-ab', '192k', str(mp3_path)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            m4a_path.unlink(missing_ok=True)
            raise Exception(f"FFmpeg转换失败: {result.stderr[-300:]}")

        m4a_path.unlink(missing_ok=True)
        logger.info(f"[{task_id}] ✅ API 兜底下载完成: {mp3_path.name}")

        task_manager.update_task(
            task_id, status='complete', progress=100,
            message="下载完成!", filename=mp3_path.name
        )
        return mp3_path.name


    def _progress_hook(self, task_id: str, on_finished=None):
        """创建进度回调函数

        Args:
            task_id: 任务ID
            on_finished: 下载完成回调，接收 yt-dlp 实际写出的文件路径
        """

        def hook(d: dict):
            if d['status'] == 'downloading':
                # 计算下载进度
                total = d.get('total_bytes') or d.get('total_bytes_estimate', 0)
                downloaded = d.get('downloaded_bytes', 0)
                percent = (downloaded / total * 100) if total > 0 else 0

                speed = d.get('speed', 0)
                speed_str = ""
                if speed:
                    speed_mb = speed / 1024 / 1024
                    speed_str = f" {speed_mb:.2f} MB/s"

                task_manager.update_task(
                    task_id,
                    status='downloading',
                    progress=percent,
                    message=f"下载中... {percent:.1f}%{speed_str}"
                )

            elif d['status'] == 'finished':
                # 记录 yt-dlp 真正写出的文件，避免事后用 glob 猜测
                if on_finished is not None and d.get('filename'):
                    on_finished(Path(d['filename']))
                task_manager.update_task(
                    task_id,
                    status='converting',
                    progress=90,
                    message="正在转换为MP3..."
                )

            elif d['status'] == 'error':
                task_manager.update_task(
                    task_id,
                    status='error',
                    progress=0,
                    message=f"下载失败: {d.get('error', '未知错误')}",
                    error=d.get('error', '未知错误')
                )

        return hook

    def download(self, url: str, task_id: str) -> Optional[str]:
        """
        下载视频音频

        Args:
            url: Bilibili视频链接
            task_id: 任务ID

        Returns:
            成功返回文件名，失败返回None
        """
        import subprocess

        logger.info(f"[{task_id}] ========== 开始下载流程 ==========")
        logger.info(f"[{task_id}] 任务ID: {task_id}")
        logger.info(f"[{task_id}] 视频URL: {url}")

        # 先获取视频信息（包括封面）
        # 注意：这段必须在 try 包裹之内 —— 它失败时若直接抛出，会穿透到 FastAPI
        # 变成 500，且任务永远停在 pending。
        info = None
        api_fallback_used = False
        try:
            with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'skip_download': True}) as ydl_pre:
                info = ydl_pre.extract_info(url, download=False)
        except Exception as e:
            logger.warning(f"[{task_id}] yt-dlp 解析失败({str(e)[:60]})，尝试 B 站 API 兜底")
            # yt-dlp 依赖抓取 bilibili.com/video/ 网页，当该路径被风控（412）时
            # 会整体失败；但 api.bilibili.com 通常仍可用，这里直接走 API。
            try:
                info = self._fetch_info_via_api(url)
                api_fallback_used = True
                logger.info(f"[{task_id}] ✓ API 兜底成功: {info.get('title','?')[:50]}")
            except Exception as e2:
                error_msg = str(e2)
                logger.error(f"[{task_id}] ❌ 视频信息解析失败(API 亦失败): {error_msg}")
                task_manager.update_task(
                    task_id,
                    status='error',
                    progress=0,
                    message=f"无法解析该链接: {error_msg}",
                    error=error_msg
                )
                return None

        title = info.get('title', 'unknown')
        title = self._sanitize_filename(title)
        # 获取封面 URL
        thumbnail_url = info.get('thumbnail')
        video_duration = info.get('duration', 0)
        video_uploader = info.get('uploader', 'unknown')

        logger.info(f"[{task_id}] ========== 视频信息解析完成 ==========")
        logger.info(f"[{task_id}] 视频标题: {title}")
        logger.info(f"[{task_id}] 视频作者: {video_uploader}")
        logger.info(f"[{task_id}] 视频时长: {video_duration} 秒")
        logger.info(f"[{task_id}] 封面URL: {thumbnail_url}")
        logger.info(f"[{task_id}] 下载目录: {self.download_dir}")
        logger.info(f"[{task_id}] 封面目录: {self.covers_dir}")

        task_manager.update_task(
            task_id,
            status='downloading',
            progress=0,
            message=f"正在下载: {title}"
        )

        # API 兜底路径：直接用 playurl 给出的音频流，绕过 yt-dlp 的网页抓取
        if api_fallback_used:
            return self._download_audio_via_api(info, title, thumbnail_url,
                                                video_uploader, task_id)

        logger.info(f"[{task_id}] 开始下载音频...")

        # 下载音频（不转换，用 m4a 格式）
        # 记录 yt-dlp 实际写出的文件：同标题重复下载时，目录下已存在上一次的产物，
        # 靠 glob 猜测会取到旧文件，导致 FFmpeg 试图原地读写同一个路径而失败。
        downloaded_path: Optional[Path] = None

        def _record(path: Path):
            nonlocal downloaded_path
            downloaded_path = path

        ydl_opts = {
            'format': 'bestaudio/best',
            'outtmpl': str(self.download_dir / f'{title}.%(ext)s'),
            'progress_hooks': [self._progress_hook(task_id, on_finished=_record)],
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'extractor_retries': 3,
            'fragment_retries': 3,
            'skip_unavailable_fragments': False,
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

            # 定位本次下载的音频文件
            # 首选 progress_hook 记录的路径（yt-dlp 权威来源）；仅在 hook 未触发时
            # 才回退到 glob，且必须过滤掉同名的 .lrc（歌词，纯文本）与 .part（中断残留）。
            matched = list(self.download_dir.glob(f'{title}.*'))

            # 清理同名的中断残留（yt-dlp 下载中断留下的 .part），避免污染后续查找
            for stale in matched:
                if stale.suffix == ".part" and stale.exists():
                    try:
                        stale.unlink()
                        logger.info(f"[{task_id}] 清理残留文件: {stale.name}")
                    except OSError:
                        pass

            if downloaded_path and downloaded_path.exists():
                audio_path = downloaded_path
            else:
                audio_files = [f for f in matched if f.suffix.lower() in AUDIO_EXTS]
                if not audio_files:
                    raise Exception("音频文件下载失败")
                audio_path = audio_files[0]
                logger.warning(
                    f"[{task_id}] progress_hook 未提供路径，回退 glob 匹配: {audio_path.name}")

            audio_size = audio_path.stat().st_size
            mp3_path = self.download_dir / f"{title}.mp3"

            # 目标与源同路径会让 FFmpeg 拒绝原地写入（重复下载同一标题时会发生）
            if audio_path.resolve() == mp3_path.resolve():
                raise Exception("下载产物与目标 MP3 同名，已存在的文件未被覆盖，请先删除后重试")

            logger.info(f"[{task_id}] 音频下载完成!")
            logger.info(f"[{task_id}] 临时音频文件: {audio_path.name}")
            logger.info(f"[{task_id}] 临时音频大小: {audio_size} bytes ({audio_size / 1024 / 1024:.2f} MB)")

            # 下载封面到 covers 文件夹
            thumbnail_path = None
            if thumbnail_url:
                try:
                    import urllib.request
                    from PIL import Image

                    # 先下载到临时文件
                    temp_thumbnail = self.covers_dir / f"{title}_cover_temp.jpg"
                    thumbnail_path = self.covers_dir / f"{title}_cover.jpg"
                    logger.info(f"[{task_id}] 开始下载封面...")
                    logger.info(f"[{task_id}] 封面保存路径: {thumbnail_path}")
                    urllib.request.urlretrieve(thumbnail_url, str(temp_thumbnail))

                    # 压缩封面图片
                    if temp_thumbnail.exists():
                        try:
                            with Image.open(temp_thumbnail) as img:
                                # 转换为 RGB 模式（处理 PNG 透明通道）
                                if img.mode in ('RGBA', 'P'):
                                    img = img.convert('RGB')
                                # 缩放到合理大小（列表展示用 300x300 足够）
                                img.thumbnail((300, 300), Image.Resampling.LANCZOS)
                                # 保存为压缩后的 JPEG（质量 80%）
                                img.save(thumbnail_path, 'JPEG', quality=80, optimize=True)
                            # 删除临时文件
                            temp_thumbnail.unlink()
                            file_size = thumbnail_path.stat().st_size
                            logger.info(f"[{task_id}] ✅ 封面下载并压缩成功!")
                            logger.info(f"[{task_id}] 封面文件名: {thumbnail_path.name}")
                            logger.info(f"[{task_id}] 封面大小: {file_size} bytes ({file_size / 1024:.1f} KB)")
                        except Exception as e:
                            logger.warning(f"[{task_id}] 封面压缩失败，使用原图: {e}")
                            # 压缩失败时使用原图
                            if thumbnail_path.exists():
                                thumbnail_path.unlink()
                            temp_thumbnail.rename(thumbnail_path)
                            if thumbnail_path.exists():
                                file_size = thumbnail_path.stat().st_size
                                logger.info(f"[{task_id}] 封面大小: {file_size} bytes ({file_size / 1024:.1f} KB)")
                    else:
                        logger.warning(f"[{task_id}] ⚠️ 封面文件未找到: {thumbnail_path}")
                    task_manager.update_task(task_id, message="正在添加封面...")
                except Exception as e:
                    logger.warning(f"[{task_id}] 封面下载失败: {e}")
                finally:
                    # 清理临时封面文件
                    if 'temp_thumbnail' in locals() and temp_thumbnail.exists():
                        try:
                            temp_thumbnail.unlink()
                        except:
                            pass

            # 使用 FFmpeg 转换为 MP3（不再嵌入封面，封面单独保存在 covers 目录）
            logger.info(f"[{task_id}] ========== 开始转换MP3 ==========")
            logger.info(f"[{task_id}] 输入文件: {audio_path}")
            logger.info(f"[{task_id}] 输出文件: {mp3_path}")
            logger.info(f"[{task_id}] 音频码率: 192kbps")

            cmd = [
                'ffmpeg', '-y', '-i', str(audio_path),
                '-ab', '192k', str(mp3_path)
            ]

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                logger.error(f"[{task_id}] ❌ FFmpeg转换失败!")
                logger.error(f"[{task_id}] 错误信息: {result.stderr}")
                raise Exception(f"FFmpeg转换失败: {result.stderr}")
            else:
                logger.info(f"[{task_id}] ✅ MP3转换成功!")

            # 清理临时文件（只删除原始音频，保留封面）
            if audio_path.exists():
                audio_path.unlink()
                logger.info(f"[{task_id}] 清理临时音频文件: {audio_path.name}")

            if mp3_path.exists():
                file_size = mp3_path.stat().st_size
                logger.info(f"[{task_id}] ========== 下载完成! ==========")
                logger.info(f"[{task_id}] ✅ MP3文件生成成功!")
                logger.info(f"[{task_id}] 文件名: {mp3_path.name}")
                logger.info(f"[{task_id}] 文件大小: {file_size} bytes ({file_size / 1024 / 1024:.2f} MB)")
                logger.info(f"[{task_id}] 文件路径: {mp3_path}")

                # 封面状态
                if thumbnail_path and thumbnail_path.exists():
                    logger.info(f"[{task_id}] 封面状态: ✅ 已保存")
                    logger.info(f"[{task_id}] 封面路径: {thumbnail_path}")
                else:
                    logger.info(f"[{task_id}] 封面状态: ⚠️ 无封面")

                # 歌词不再自动获取，由前端按钮触发 ASR 转写
                logger.info(f"[{task_id}] ========== 歌词获取结束 ==========")

                logger.info(f"[{task_id}] ========== 任务结束 ==========")

                task_manager.update_task(
                    task_id,
                    status='complete',
                    progress=100,
                    message="下载完成!",
                    filename=mp3_path.name
                )
                return mp3_path.name
            else:
                raise Exception("MP3 转换失败")

        except yt_dlp.utils.DownloadError as e:
            error_msg = str(e)
            logger.error(f"[{task_id}] ❌ 下载失败 (yt-dlp error)")
            logger.error(f"[{task_id}] 错误信息: {error_msg}")
            task_manager.update_task(
                task_id,
                status='error',
                message=f"下载失败: {error_msg}",
                error=error_msg
            )
            return None

        except Exception as e:
            error_msg = str(e)
            logger.error(f"[{task_id}] ❌ 发生错误")
            logger.error(f"[{task_id}] 错误类型: {type(e).__name__}")
            logger.error(f"[{task_id}] 错误信息: {error_msg}")
            import traceback
            logger.error(f"[{task_id}] 堆栈跟踪:\n{traceback.format_exc()}")
            task_manager.update_task(
                task_id,
                status='error',
                message=f"错误: {error_msg}",
                error=error_msg
            )
            return None

    def fetch_lyrics(self, title: str, uploader: str,
                     audio_path: Optional[Path] = None) -> Optional[str]:
        """获取歌词 / 字幕：在线歌词库 → 文本模型 → ASR 兜底

        1. deepseek-v4.1-flash 分析文件名：判断是歌曲 / 电影 / 课程，提取歌名、歌手，
           并识别是否为翻唱、方言、改词等非原版（variant）。
        2. 歌曲（原版）：先查在线歌词库（酷狗/网易云）并校验标题、歌手与歌词时长覆盖；
           找不到再让 deepseek-v4.1-flash 依据知识给出歌词（不确定则 NO_LYRICS）。
        3. 翻唱/方言版、电影、课程等：直接走 mimo-v2.6-pro 的音频转写
           （歌曲用歌词提示词，电影/课程用对白/字幕提示词）。
        """
        if not audio_path or not Path(audio_path).exists():
            return None
        path = Path(audio_path)
        try:
            meta = self._analyze_media_filename(path.stem)
        except Exception as e:
            logger.warning(f"媒体信息识别失败: {e}")
            meta = {"kind": "song", "title": path.stem, "artist": "", "variant": False}
        kind = meta.get("kind") or "song"
        clean_title = meta.get("title") or path.stem
        artist = meta.get("artist") or ""

        if kind == "song" and not meta.get("variant"):
            duration = self._get_duration(path)
            text = self._fetch_online_lyrics(clean_title, artist, duration)
            if text:
                logger.info(f"歌词命中在线歌词库（{clean_title} - {artist or '未知歌手'}）")
                return text
            text = self._ask_llm_lyrics(meta)
            if text:
                logger.info(f"歌词由模型知识返回（{clean_title} - {artist or '未知歌手'}）")
                return text
        elif kind == "song":
            logger.info(f"识别为非原版歌曲（{path.stem}），跳过在线歌词/模型，直接 ASR")

        return self._lyrics_from_asr(path, clean_title, kind=kind)

    def _get_duration(self, audio_path: Path) -> float:
        try:
            import subprocess
            r = subprocess.run(
                ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                 '-of', 'default=noprint_wrappers=1:nokey=1', str(audio_path)],
                capture_output=True, text=True, timeout=10
            )
            return float(r.stdout.strip() or 0)
        except Exception:
            return 0.0

    @staticmethod
    def _norm_text(s: str) -> str:
        return re.sub(r'[^\w一-鿿]+', '', (s or '').lower())

    @staticmethod
    def _parse_lrc_lyrics(raw: str):
        """把 LRC 行转成纯文本歌词，返回 (文本, 最后时间戳秒)"""
        lines = []
        last_ts = 0.0
        for line in (raw or '').lstrip('\ufeff').splitlines():
            line = line.lstrip('\ufeff').strip()
            if not line:
                continue
            if re.match(r'^\[(?:ti|ar|al|by|offset|hash|qq|total|id|sign|length|re|ve|au|kana):', line, re.I):
                continue
            if re.match(r'^\[[a-zA-Z]+:.*\]$', line):
                continue
            for m in re.finditer(r'\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]', line):
                ts = int(m.group(1)) * 60 + int(m.group(2))
                if m.group(3):
                    ms = m.group(3)
                    ts += float('0.' + (ms if len(ms) == 3 else ms.ljust(3, '0')[:3]))
                last_ts = max(last_ts, ts)
            text = re.sub(r'\[[0-9]{1,3}:[0-9]{2}(?:[.:][0-9]{1,3})?\]', '', line).strip()
            if re.match(r'^\[[a-zA-Z]+:', text):
                continue
            text = re.sub(r'\s+', ' ', text).strip()
            if not text:
                continue
            if re.match(r'^(?:作词|作曲|编曲|制作人|监制|出品|发行|录音|混音|母带|和声|吉他|贝斯|鼓|键盘|弦乐|企划|OP|SP|词|曲)\s*[:：]', text, re.I):
                continue
            lines.append(text)
        if not lines:
            return None, 0.0
        text = '\n'.join(lines).strip()
        if len(text) < 8:
            return None, last_ts
        if re.search(r'纯音乐.{0,4}(请欣赏|没有填词)', text):
            return None, last_ts
        if re.search(r'(?:BPM|Beat说明|如需分轨|调式|调号)[:：]', text):
            return None, last_ts
        return text, last_ts

    @staticmethod
    def _lyrics_coverage_ok(last_ts: float, duration: float) -> bool:
        """长音频要求歌词时间轴覆盖至少约 55%，且必须带时间轴；否则可能是片段或无关文本"""
        if duration and duration >= 60:
            if last_ts <= 0:
                return False
            if last_ts < duration * 0.55:
                return False
        return True

    def _fetch_kugou_lyrics(self, title: str, artist: str, duration: float = 0.0) -> Optional[str]:
        import requests
        import base64
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass
        headers = {
            'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148',
            'Referer': 'https://m.kugou.com/',
        }
        nt, na = self._norm_text(title), self._norm_text(artist)
        if not nt:
            return None
        try:
            r = requests.get('https://mobilecdn.kugou.com/api/v3/search/song',
                             params={'format': 'json', 'keyword': f'{title} {artist}'.strip(),
                                     'page': 1, 'pagesize': 5},
                             headers=headers, timeout=15, verify=False)
            infos = (r.json().get('data') or {}).get('info') or []
        except Exception as e:
            logger.info(f"酷狗搜索失败: {e}")
            return None
        matched = []
        for x in infos:
            fn = self._norm_text(x.get('filename') or '')
            if nt not in fn:
                continue
            if na and na not in fn:
                continue
            matched.append(x)
        if not matched:
            return None
        if duration:
            matched.sort(key=lambda x: abs(float(x.get('duration') or 0) - duration))
        attempts = 0
        for item in matched[:3]:
            dur_i = int(float(item.get('duration') or 0))
            keywords = []
            for kw in (f'{title} {artist} {dur_i}'.strip(), f'{title} {artist}'.strip(), title):
                if kw and kw not in keywords:
                    keywords.append(kw)
            for kw in keywords:
                try:
                    rr = requests.get('https://krcs.kugou.com/search',
                                      params={'ver': 1, 'man': 'yes', 'client': 'mobi', 'keyword': kw},
                                      headers=headers, timeout=15, verify=False)
                    cands = rr.json().get('candidates') or []
                except Exception:
                    cands = []
                for c in cands[:6]:
                    attempts += 1
                    if attempts > 12:
                        return None
                    csong = self._norm_text(c.get('song') or '')
                    csinger = self._norm_text(c.get('singer') or '')
                    if nt and nt not in csong and csong not in nt:
                        continue
                    if na and na not in csinger and na not in csong and na not in self._norm_text((c.get('song') or '') + (c.get('singer') or '')):
                        continue
                    try:
                        dd = requests.get('https://lyrics.kugou.com/download',
                                          params={'ver': 1, 'client': 'pc', 'id': c.get('id'),
                                                  'accesskey': c.get('accesskey'), 'fmt': 'lrc', 'charset': 'utf8'},
                                          headers=headers, timeout=15, verify=False)
                        content = (dd.json() or {}).get('content')
                        if not content:
                            continue
                        raw = base64.b64decode(content).decode('utf-8', 'ignore')
                    except Exception:
                        continue
                    text, last_ts = self._parse_lrc_lyrics(raw)
                    if text and self._lyrics_coverage_ok(last_ts, duration):
                        return text
        return None

    def _fetch_netease_lyrics(self, title: str, artist: str, duration: float = 0.0) -> Optional[str]:
        import requests
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36',
            'Referer': 'https://music.163.com/',
        }
        nt, na = self._norm_text(title), self._norm_text(artist)
        if not nt:
            return None
        try:
            r = requests.get('https://music.163.com/api/search/get/web',
                             params={'s': f'{title} {artist}'.strip(), 'type': 1, 'limit': 10, 'offset': 0},
                             headers=headers, timeout=15)
            songs = (r.json().get('result') or {}).get('songs') or []
        except Exception as e:
            logger.info(f"网易云歌词搜索失败: {e}")
            return None
        for song in songs[:8]:
            sn = self._norm_text(song.get('name') or '')
            if nt not in sn and sn not in nt:
                continue
            singers = self._norm_text(' '.join(a.get('name') or '' for a in (song.get('artists') or [])))
            if na:
                if na not in singers and na not in sn:
                    continue
            elif sn != nt:
                continue
            try:
                lr = requests.get('https://music.163.com/api/song/lyric',
                                  params={'id': song.get('id'), 'lv': -1, 'kv': -1, 'tv': -1},
                                  headers=headers, timeout=15)
                raw = ((lr.json().get('lrc') or {}).get('lyric') or '')
            except Exception:
                continue
            text, last_ts = self._parse_lrc_lyrics(raw)
            if text and self._lyrics_coverage_ok(last_ts, duration):
                return text
        return None

    def _fetch_online_lyrics(self, title: str, artist: str, duration: float = 0.0) -> Optional[str]:
        text = self._fetch_kugou_lyrics(title, artist, duration)
        if text:
            return text
        return self._fetch_netease_lyrics(title, artist, duration)

    def _opencode_chat(self, model: str, prompt: str, timeout: int = 60,
                       session: str = "music-lyrics") -> Optional[str]:
        import requests
        cfg = self._opencode_llm_config()
        if not cfg:
            return None
        api_url, api_key = cfg
        try:
            r = requests.post(api_url + '/chat/completions',
                              headers={'Authorization': f'Bearer {api_key}',
                                       'Content-Type': 'application/json',
                                       'x-opencode-session': session},
                              json={'model': model, 'messages': [{'role': 'user', 'content': prompt}]},
                              timeout=timeout)
            if r.status_code >= 400:
                logger.warning(f"模型 {model} 请求失败: HTTP {r.status_code} {r.text[:120]}")
                return None
            data = r.json()
            return ((data.get('choices') or [{}])[0].get('message') or {}).get('content') or ''
        except Exception as e:
            logger.warning(f"模型 {model} 调用失败: {e}")
            return None

    def _analyze_media_filename(self, stem: str) -> dict:
        cache = getattr(self, '_media_meta_cache', None)
        if cache is None:
            cache = {}
            self._media_meta_cache = cache
        if stem in cache:
            return cache[stem]
        prompt = (
            "你是音乐/视频资料整理助手。根据音频文件名判断内容类型并提取信息，只输出 JSON，不要解释：\n"
            '{"kind":"song|movie|course|other","title":"作品名","artist":"歌手/作者（没有就空字符串）","variant":false}\n'
            "variant=true 表示翻唱/方言版/恶搞/改词/混音/DJ版/伴奏/片段等非原版。\n"
            f"文件名：{stem}"
        )
        meta = None
        reply = self._opencode_chat("deepseek-v4.1-flash", prompt, timeout=30, session="music-lyrics-meta")
        if reply:
            m = re.search(r'\{.*\}', reply, re.S)
            if m:
                try:
                    d = json.loads(m.group(0))
                    kind = str(d.get('kind') or 'song').lower()
                    if kind not in ('song', 'movie', 'course', 'other'):
                        kind = 'other'
                    meta = {
                        'kind': kind,
                        'title': str(d.get('title') or stem).strip(),
                        'artist': str(d.get('artist') or '').strip(),
                        'variant': bool(d.get('variant')),
                    }
                except Exception:
                    meta = None
        if not meta:
            meta = {'kind': 'song', 'title': stem, 'artist': '', 'variant': False}
        cache[stem] = meta
        logger.info(f"媒体识别: {stem} -> {meta}")
        return meta

    def _ask_llm_lyrics(self, meta: dict) -> Optional[str]:
        title = meta.get('title') or ''
        artist = meta.get('artist') or ''
        if not title:
            return None
        prompt = (
            f"请根据你的知识给出歌曲《{title}》{('（' + artist + '）') if artist else ''}的完整歌词。\n"
            "只输出歌词正文，每句一行；不要解释、不要加标题或说明。\n"
            "如果你无法确认完整准确的歌词，只输出 NO_LYRICS，不要编造。"
        )
        reply = self._opencode_chat("deepseek-v4.1-flash", prompt, timeout=60, session="music-lyrics-model")
        if not reply:
            return None
        text = reply.strip()
        if not text or 'NO_LYRICS' in text.upper():
            return None
        if any(k in text for k in ('无法提供', '无法确认', '抱歉', '不能提供', '版权')):
            return None
        text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
        text = re.sub(r'\s*```$', '', text).strip()
        if len(text) < 30:
            return None
        return text

    def _lyrics_from_asr(self, audio_path: Path, title: str, kind: str = "song") -> Optional[str]:
        """使用 opencode mimo-v2.6-pro 做音频转写（歌曲转歌词，电影/课程转对白字幕）"""
        try:
            if not self._opencode_llm_config():
                return None

            audio_bytes = audio_path.read_bytes()
            duration = self._get_duration(audio_path)
            if len(audio_bytes) > 7_500_000 or duration > 180:
                return self._asr_chunked(audio_path, kind=kind)

            text = self._call_asr(audio_bytes, kind=kind)
            if not text:
                logger.info("ASR 返回空文本")
                return None

            raw_lines = [l.strip() for l in text.split('\n') if l.strip()]
            lines = []
            for l in raw_lines:
                parts = re.split(r'(?<=[。！？；.!?])', l)
                for part in parts:
                    part = part.strip()
                    if part:
                        lines.append(part)
            if not lines:
                return None

            logger.info(f"ASR 转写成功: {len(lines)} 行")
            return '\n'.join(lines)

        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                logger.warning("ASR API key 过期或无效，跳过歌词")
            else:
                logger.warning(f"ASR API 错误: {e.code} {e.reason}")
            return None
        except Exception as e:
            logger.warning(f"ASR 歌词获取失败: {e}")
            return None

    def _asr_chunked(self, audio_path: Path, kind: str = "song") -> Optional[str]:
        """分段 ASR 转写：长音频（歌曲 >3 分钟或大文件）切成 2 分钟一段再拼接。"""
        import subprocess
        import tempfile

        total_duration = self._get_duration(audio_path)
        if total_duration <= 0:
            return None

        CHUNK_SEC = 120
        num_chunks = int(total_duration // CHUNK_SEC) + (
            1 if total_duration % CHUNK_SEC > 10 else 0
        )
        num_chunks = max(1, min(num_chunks, 60))

        logger.info(f"  长音频({total_duration/60:.1f}分钟)，分 {num_chunks} 段转写")

        all_lines = []
        for i in range(num_chunks):
            start = i * CHUNK_SEC
            with tempfile.NamedTemporaryFile(suffix='.mp3', delete=False) as tmp:
                tmp_path = Path(tmp.name)

            try:
                subprocess.run(
                    ['ffmpeg', '-y', '-i', str(audio_path),
                     '-ss', str(start), '-t', str(CHUNK_SEC),
                     '-ac', '1', '-ar', '16000', '-c:a', 'libmp3lame',
                     '-q:a', '5', str(tmp_path)],
                    capture_output=True, timeout=60
                )
                if not tmp_path.exists() or tmp_path.stat().st_size < 1000:
                    continue

                chunk_bytes = tmp_path.read_bytes()
                if len(chunk_bytes) > 7_500_000:
                    logger.info(f"  段 {i+1} 仍过大，跳过")
                    continue

                text = self._call_asr(chunk_bytes, kind=kind)
                if text:
                    parts = re.split(r'(?<=[。！？；.!?])', text)
                    for part in parts:
                        part = part.strip()
                        if part:
                            all_lines.append(part)
                    logger.info(f"  段 {i+1}/{num_chunks}: {len(text)} 字符")
                else:
                    logger.info(f"  段 {i+1}/{num_chunks}: 无结果")

            except Exception as e:
                logger.warning(f"  段 {i+1} 转写失败: {e}")
            finally:
                tmp_path.unlink(missing_ok=True)

        if not all_lines:
            return None

        logger.info(f"ASR 分段转写完成: {len(all_lines)} 行（{num_chunks} 段）")
        return '\n'.join(all_lines)

    def _opencode_llm_config(self):
        """读取 opencode 共用的模型配置（/root/novel-generator/llm.json），返回 (api_url, api_key)。"""
        cfg_path = os.environ.get('OPENCODE_LLM_CONFIG', '/root/novel-generator/llm.json')
        try:
            cfg = json.loads(Path(cfg_path).read_text(encoding='utf-8'))
        except Exception as e:
            logger.warning(f"读取模型配置失败: {e}")
            return None
        api_url = str(cfg.get('api_url') or '').strip().rstrip('/')
        api_key = str(cfg.get('api_key') or '').strip()
        if not api_url or not api_key:
            return None
        return api_url, api_key

    def _call_asr(self, audio_bytes: bytes, kind: str = "song") -> Optional[str]:
        """用 opencode 的 mimo-v2.6-pro 模型转写一段音频（歌曲=歌词，电影/课程=对白字幕）"""
        import requests

        cfg = self._opencode_llm_config()
        if not cfg:
            logger.warning("ASR 模型配置缺失（/root/novel-generator/llm.json）")
            return None
        api_url, api_key = cfg
        model = "mimo-v2.6-pro"
        audio_b64 = base64.b64encode(audio_bytes).decode('utf-8')
        if kind in ("movie", "course", "other"):
            prompt = (
                "这是一段视频/音频的节选。请把其中能听到的人声对白/讲解逐句完整转写为字幕文本，"
                "保持原有顺序，一句一行；只输出转写结果，不要解释、不要加标题。"
            )
        else:
            prompt = (
                "这是一段音频/歌曲片段。请从头到尾完整转写其中的人声歌词为中文文本，"
                "保持原有顺序；重复出现的副歌、重复歌词也要逐次完整写出，不要省略、合并或跳过重复部分；"
                "听不清的地方按发音记录。只输出转写结果，不要解释、不要加标题。"
            )
        body = {
            "model": model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "input_audio",
                     "input_audio": {"data": f"data:audio/mp3;base64,{audio_b64}"}},
                ],
            }],
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "x-opencode-session": "music-asr",
        }
        try:
            r = requests.post(api_url + "/chat/completions", headers=headers,
                              json=body, timeout=300)
            if r.status_code in (401, 403):
                logger.warning(f"ASR({model}) 请求被拒绝: HTTP {r.status_code} {r.text[:120]}")
                return None
            r.raise_for_status()
            data = r.json()
            text = (data.get("choices", [{}])[0]
                    .get("message", {}).get("content", "") or "").strip()
            if text:
                logger.info(f"ASR({model}/{kind}) 转写 {len(text)} 字符")
                return text
            logger.info(f"ASR({model}/{kind}) 返回空文本")
            return None
        except Exception as e:
            logger.warning(f"ASR({model}) 调用失败: {e}")
            return None

    def _sanitize_filename(self, filename: str) -> str:
        """清理文件名中的非法字符"""
        # Windows/Mac/Linux 不允许的字符
        illegal_chars = '<>:"/\\|?*'
        for char in illegal_chars:
            filename = filename.replace(char, '_')

        # 限制长度
        if len(filename) > 100:
            filename = filename[:100]

        return filename.strip()


# 创建全局下载器实例
downloader = Downloader()