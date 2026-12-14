import os
import io
import glob
import time
import hmac
import uuid
import hashlib
import aiohttp
from urllib.parse import quote, urlsplit
from PIL import Image, ImageFilter
from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star, StarTools
from astrbot.api import AstrBotConfig, logger
from astrbot.api.message_components import Node, Plain, Image as CompImage
import astrbot.api.message_components as Comp
from astrbot.core.star.star import star_map
from bs4 import BeautifulSoup
import re

DEFAULT_MIRRORS = ["missav.media", "missav.fans", "missav.live", "missav123.com"]
DEFAULT_TIMEOUT = 12
DEAD_COOLDOWN = 120
CACHE_MAX_AGE = 3600
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
CF_MARKERS = ("Just a moment", "cf-browser-verification", "cType: 'managed'", "challenges.cloudflare.com")
VARIANT_SUFFIXES = ("-chinese-subtitle", "-english-subtitle", "-uncensored-leak", "-leak")
AUTO_LOOKUP_PATTERN = re.compile(r"\A[A-Z]{2,}-[0-9]{3,}\Z", re.IGNORECASE | re.ASCII)
EMOJI_FOUND = 175
EMOJI_MISSING = 357

CACHE_SUBDIR = "cache"
BASE_HOST = "client-rapi-missav.recombee.com"
DATABASE_ID = "missav-default"
PUBLIC_TOKEN = "Ikkg568nlM51RHvldlPvc2GzZPE9R4XGzaH9Qj4zK9npbbbTly1gj9K4mgRn0QlV"


class AutoLookupEnabled(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        plugin = star_map.get(__name__)
        config = plugin.config if plugin else None
        if not config or not config.get("auto_lookup_enabled", False):
            return False

        prefixes = config.get("auto_lookup_prefixes")
        if not isinstance(prefixes, list):
            return False

        messages = event.get_messages()
        if not messages or not all(isinstance(part, Plain) for part in messages):
            return False

        message = event.get_message_str().strip()
        if "".join(part.text for part in messages).strip() != message:
            return False

        prefix = message.partition("-")[0].upper()
        return any(isinstance(item, str) and item.strip().upper() == prefix for item in prefixes)


class MissAVFetchError(RuntimeError):
    pass


class MissAVPlugin(Star):
    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.config = config or {}
        self._dead_hosts: dict[str, float] = {}
        self._cache_dir = StarTools.get_data_dir("astrbot_plugin_missAV") / CACHE_SUBDIR
        logger.info(f"MissAV 插件配置已加载，镜像: {self._mirror_list()}")

    async def initialize(self):
        self._ensure_cache_dir()
        self._clean_cache()

    def _ensure_cache_dir(self) -> str:
        os.makedirs(self._cache_dir, exist_ok=True)
        return str(self._cache_dir)

    def _clean_cache(self, max_age: int | None = CACHE_MAX_AGE):
        now = time.time()
        for f in glob.glob(os.path.join(self._ensure_cache_dir(), "*")):
            try:
                if max_age is None or now - os.path.getmtime(f) > max_age:
                    os.remove(f)
            except OSError:
                pass

    def _get_proxy(self):
        return self.config.get("missav_proxy", "")

    def _get_blur_level(self):
        return self.config.get("missav_blur_level", 5)

    def _get_timeout(self):
        try:
            return max(3, int(self.config.get("missav_timeout", DEFAULT_TIMEOUT)))
        except (TypeError, ValueError):
            return DEFAULT_TIMEOUT

    def _client_timeout(self) -> aiohttp.ClientTimeout:
        total = self._get_timeout()
        return aiohttp.ClientTimeout(total=total, connect=min(5, total))

    @staticmethod
    def _normalize_host(value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        if "://" in value:
            value = urlsplit(value).netloc or value
        else:
            value = value.split("/")[0]
        return value.strip().strip("/")

    def _mirror_list(self) -> list[str]:
        raw = self.config.get("missav_mirrors")
        if isinstance(raw, str):
            raw = raw.split(",")
        if not isinstance(raw, (list, tuple)):
            raw = DEFAULT_MIRRORS
        hosts = []
        for item in raw:
            if not isinstance(item, str):
                continue
            host = self._normalize_host(item)
            if host and host not in hosts:
                hosts.append(host)
        return hosts or list(DEFAULT_MIRRORS)

    def _is_dead(self, host: str) -> bool:
        return self._dead_hosts.get(host, 0) > time.time()

    def _mark_dead(self, host: str):
        self._dead_hosts[host] = time.time() + DEAD_COOLDOWN

    def _blur_image(self, img_path: str) -> str:
        if not img_path or not os.path.exists(img_path):
            return img_path
        blur = self._get_blur_level()
        if blur <= 0:
            return img_path
        try:
            with Image.open(img_path) as img:
                blurred = img.filter(ImageFilter.GaussianBlur(radius=blur))
            out_path = f"{os.path.splitext(img_path)[0]}_blur.jpg"
            buf = io.BytesIO()
            blurred.save(buf, "JPEG")
            if not self._atomic_write(out_path, buf.getvalue()):
                return img_path
            return out_path
        except Exception as e:
            logger.error(f"模糊图片失败: {e}")
            return img_path

    def _sign_path(self, path: str) -> str:
        ts = int(time.time())
        unsigned = f"/{DATABASE_ID}{path}"
        if "?" in unsigned:
            unsigned += f"&frontend_timestamp={ts}"
        else:
            unsigned += f"?frontend_timestamp={ts}"
        signature = hmac.new(PUBLIC_TOKEN.encode("utf-8"), unsigned.encode("utf-8"), hashlib.sha1).hexdigest()
        return unsigned + f"&frontend_sign={signature}"

    async def _fetch(self, url: str, referer: str = "") -> tuple[int, str]:
        proxy = self._get_proxy()
        timeout = self._client_timeout()
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
        }
        if referer:
            headers["Referer"] = referer
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers, proxy=proxy if proxy else None) as resp:
                return resp.status, await resp.text()

    async def _fetch_page(self, video_id: str) -> tuple[str, str | None]:
        last_error = ""
        for host in self._mirror_list():
            if self._is_dead(host):
                continue
            url = f"https://{host}/cn/{video_id}"
            try:
                status, html = await self._fetch(url, referer=f"https://{host}/")
            except Exception as e:
                last_error = f"{host}: {type(e).__name__}"
                self._mark_dead(host)
                logger.warning(f"镜像 {host} 请求异常: {e}")
                continue

            if status == 404:
                return host, None
            if status != 200:
                last_error = f"{host}: HTTP {status}"
                if status in (403, 429, 503):
                    self._mark_dead(host)
                logger.warning(f"镜像 {host} 返回 {status}")
                continue
            if any(marker in html for marker in CF_MARKERS):
                last_error = f"{host}: Cloudflare 验证页"
                self._mark_dead(host)
                logger.warning(f"镜像 {host} 被 Cloudflare 拦截")
                continue
            if "space-y-2" not in html and "<h1" not in html:
                last_error = f"{host}: 页面结构异常"
                self._mark_dead(host)
                logger.warning(f"镜像 {host} 返回的页面缺少关键结构")
                continue
            return host, html

        raise MissAVFetchError(last_error or "所有镜像均不可用")

    async def _post_json(self, path: str, json_body: dict):
        signed_path = self._sign_path(path)
        url = f"https://{BASE_HOST}{signed_path}"
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        proxy = self._get_proxy()
        timeout = self._client_timeout()
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=json_body, headers=headers, proxy=proxy if proxy else None) as resp:
                return await resp.json()

    @staticmethod
    def _atomic_write(path: str, data: bytes) -> bool:
        tmp = f"{path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            # Windows 下并发 replace 同一目标会短暂拒绝访问，重试几次即可
            for attempt in range(3):
                try:
                    os.replace(tmp, path)
                    return True
                except OSError:
                    if attempt == 2:
                        raise
                    time.sleep(0.05)
        except OSError as e:
            logger.warning(f"写入文件失败: {path}, {e}")
            return False
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    @staticmethod
    def _safe_name(video_id: str) -> str:
        name = re.sub(r"[^0-9a-z._-]", "_", video_id.strip().lower())
        return name.strip("._") or "cover"

    async def _download_image(self, url: str, video_id: str) -> str:
        path = os.path.join(self._ensure_cache_dir(), f"{self._safe_name(video_id)}.jpg")
        proxy = self._get_proxy()
        timeout = self._client_timeout()
        # 带 Referer 会 403，别加
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                async with session.get(url, headers={"User-Agent": USER_AGENT}, proxy=proxy if proxy else None) as resp:
                    if resp.status != 200:
                        logger.warning(f"下载图片失败: {url}, 状态码: {resp.status}")
                        return None
                    data = await resp.read()
                    if not (data.startswith(b"\xff\xd8") or data.startswith(b"\x89PNG")):
                        logger.warning(f"封面返回的不是图片: {url}")
                        return None
                    if not self._atomic_write(path, data):
                        return None
                    return path
            except Exception as e:
                logger.error(f"下载图片发生错误: {url}, 错误: {e}")
        return None

    async def _get_video_info(self, video_id: str):
        host, html = await self._fetch_page(video_id)
        if html is None:
            return None
        video = self._parse_video_page(html, video_id)
        if video:
            logger.info(f"命中镜像 {host}: {video_id}")
        return video

    def _parse_video_page(self, html: str, video_id: str):
        soup = BeautifulSoup(html, "lxml")

        title_el = soup.find("h1")
        if title_el and ("找不到页面" in title_el.text or "404" in title_el.text):
            return None

        # 查找所有信息容器
        info_container = soup.find("div", class_="space-y-2")

        # 番号
        video_code = video_id
        code_match = re.search(r'[A-Z]{2,}-\d{3,}', video_id.upper())
        if code_match:
            video_code = code_match.group(0)

        # 标题
        title = video_id
        if info_container:
            for div in info_container.find_all("div", class_="text-secondary"):
                if "标题" in div.text or "Title" in div.text:
                    span = div.find("span", class_="font-medium")
                    if span:
                        title = span.text.strip()
                        break

        # 中文标题
        chinese_title = title_el.text.strip() if title_el else ""
        if chinese_title.upper().startswith(video_code.upper()):
            chinese_title = chinese_title[len(video_code):].lstrip(" -—:|")

        if title == video_id and chinese_title:
            title = chinese_title

        publish_date = ""
        manufacturer = ""
        series = ""
        actresses = []
        actors = []
        genres = []
        description = ""
        magnet = ""

        if info_container:
            for div in info_container.find_all("div", class_="text-secondary"):
                text = div.get_text()
                # 发行日期
                if "发行日期" in text or "Release Date" in text:
                    time_el = div.find("time")
                    if time_el:
                        publish_date = time_el.text.strip()
                # 番号
                if "番号" in text or "Code" in text:
                    span = div.find("span", class_="font-medium")
                    if span:
                        video_code = span.text.strip()
                # 制造商/发行商
                if "メーカー" in text or "Maker" in text or "发行商" in text:
                    a = div.find("a")
                    if a:
                        manufacturer = a.text.strip()
                # 系列
                if "シリーズ" in text or "Series" in text or "系列" in text:
                    a = div.find("a")
                    if a:
                        series = a.text.strip()
                # 女优
                if "女優" in text or "女优" in text or "Actress" in text:
                    for a in div.find_all("a"):
                        actresses.append(a.text.strip())
                # 男优
                if "男優" in text or "男优" in text or "Actor" in text:
                    for a in div.find_all("a"):
                        actors.append(a.text.strip())
                # 类型
                if "类型" in text or "Genre" in text or "類型" in text:
                    for a in div.find_all("a"):
                        genres.append(a.text.strip())

        # 磁链
        magnet_el = soup.find("a", href=re.compile(r'^magnet:\?xt='))
        if magnet_el:
            magnet = magnet_el.get("href", "")

        # 详情：站点给 div 追加了 mb-1，class_ 整串匹配会失效
        desc_el = soup.select_one("div.text-secondary.break-all.line-clamp-2")
        if desc_el is None:
            desc_el = soup.find(
                "div", class_=lambda c: c and "text-secondary" in c and "line-clamp-2" in c
            )
        if desc_el is not None:
            description = desc_el.get_text(strip=True)
        else:
            # og:description 是乱码，取 name=description
            meta_desc = soup.find("meta", {"name": "description"}) or soup.find(
                "meta", {"property": "og:description"}
            )
            if meta_desc:
                description = meta_desc.get("content", "").strip()

        # 封面图
        og_image = soup.find("meta", property="og:image")
        thumbnail = (og_image.get("content") or "").strip() if og_image else ""
        if thumbnail.startswith("//"):
            thumbnail = "https:" + thumbnail
        if not thumbnail:
            thumbnail = f"https://fourhoi.com/{video_id.lower()}/cover-n.jpg"
        logger.info(f"最终封面图URL: {thumbnail}")

        return {
            "title": title,
            "chinese_title": chinese_title,
            "video_code": video_code,
            "publish_date": publish_date,
            "manufacturer": manufacturer,
            "series": series,
            "actresses": actresses,
            "actors": actors,
            "genres": genres,
            "description": description,
            "magnet": magnet,
            "thumbnail": thumbnail
        }

    @staticmethod
    def _strip_variant_suffix(video_id: str) -> str:
        lowered = video_id.lower()
        for suffix in VARIANT_SUFFIXES:
            if lowered.endswith(suffix):
                return video_id[: -len(suffix)]
        return video_id

    async def _search(self, query: str, count: int = 10):
        path = f"/search/users/{quote('anonymous', safe='')}/items/"
        body = {"searchQuery": query, "count": count, "cascadeCreate": True, "returnProperties": True}
        data = await self._post_json(path, body)
        videos = data.get("recomms", [])
        results = []
        for v in videos[:count]:
            results.append({"id": v["id"], "title": v.get("values", {}).get("title", v["id"])})
        return results

    @filter.command("missav", alias={"番号", "车牌"})
    async def get_video_info(self, event: AstrMessageEvent, video_id: str = ""):
        """根据视频ID获取视频信息"""
        video_id = video_id.strip().split("/")[-1]
        if not video_id:
            yield event.plain_result("请提供视频ID，例如: /missav ABC-123")
            return
        async for result in self._lookup_video(event, video_id):
            yield result

    @filter.custom_filter(AutoLookupEnabled, False)
    @filter.regex(AUTO_LOOKUP_PATTERN)
    async def auto_lookup(self, event: AstrMessageEvent):
        """Look up a standalone video ID."""
        video_id = event.get_message_str().strip()
        async for result in self._lookup_video(event, video_id, automatic=True):
            yield result

    async def _set_emoji(self, event: AstrMessageEvent, emoji_id: int):
        if not self.config.get("enable_emoji_reaction", True):
            return
        # 消息表情回应只有 OneBot 平台支持
        if event.get_platform_name() != "aiocqhttp":
            return
        bot = getattr(event, "bot", None)
        if not bot:
            return
        try:
            await bot.set_msg_emoji_like(
                message_id=event.message_obj.message_id,
                emoji_id=emoji_id,
                set=True,
            )
        except Exception as e:
            logger.debug(f"贴表情失败 (emoji_id: {emoji_id}): {e}")

    async def _react_result(
        self, event: AstrMessageEvent, *, found: bool, automatic: bool
    ):
        if not automatic:
            return
        await self._set_emoji(event, EMOJI_FOUND if found else EMOJI_MISSING)

    async def _lookup_video(
        self, event: AstrMessageEvent, video_id: str, *, automatic: bool = False
    ):
        display_id = video_id.strip()
        video_id = self._strip_variant_suffix(video_id).lower()
        try:
            self._clean_cache()
            video = await self._get_video_info(video_id)
            if not video:
                await self._react_result(event, found=False, automatic=automatic)
                if not automatic:
                    yield event.plain_result(f"未找到番号为 {display_id} 的影片信息。")
                return
            await self._react_result(event, found=True, automatic=automatic)
            
            # 获取配置的显示字段
            display_fields = self.config.get("display_fields", ["番号", "标题", "中文标题", "发行日期", "详情", "女优", "男优", "类型", "发行商", "系列", "磁链", "封面"])
            
            # 定义字段映射和处理逻辑
            field_map = [
                ("番号", "video_code", lambda x: x),
                ("标题", "title", lambda x: x),
                ("中文标题", "chinese_title", lambda x: x),
                ("发行日期", "publish_date", lambda x: x),
                ("详情", "description", lambda x: x),
                ("女优", "actresses", lambda x: ", ".join(x) if isinstance(x, list) else x),
                ("男优", "actors", lambda x: ", ".join(x) if isinstance(x, list) else x),
                ("类型", "genres", lambda x: ", ".join(x) if isinstance(x, list) else x),
                ("发行商", "manufacturer", lambda x: x),
                ("系列", "series", lambda x: x),
                ("磁链", "magnet", lambda x: x),
            ]

            info_parts = []
            for label, key, formatter in field_map:
                if label in display_fields and video.get(key):
                    val = formatter(video[key])
                    if val:
                        info_parts.append(f"{label}: {val}")
            
            # 过滤掉空的 info_parts 并合并
            info = "\n".join(info_parts)

            # 封面处理
            show_cover = "封面" in display_fields
            img_path = None
            if show_cover and video['thumbnail']:
                img_path = await self._download_image(video['thumbnail'], video_id)
                if img_path:
                    img_path = self._blur_image(img_path)

            # 合并转发判断
            enable_forward = self.config.get("enable_forward", False)
            if enable_forward and event.get_platform_name() == "aiocqhttp":
                content = [Plain(info)]
                if img_path:
                    content.append(CompImage.fromFileSystem(img_path))

                node = Node(
                    uin=event.message_obj.self_id,
                    name="影片信息",
                    content=content
                )
                if img_path:
                    try:
                        await event.send(MessageChain([node]))
                    except Exception as e:
                        logger.warning(f"合并转发带图发送失败，回退到无图合并转发: {e}")
                        await event.send(MessageChain([Node(
                            uin=event.message_obj.self_id,
                            name="影片信息",
                            content=[Plain(info)]
                        )]))
                else:
                    yield event.chain_result([node])
                return

            # 普通发送
            if img_path:
                try:
                    await event.send(MessageChain([Comp.Plain(info), Comp.Image.fromFileSystem(img_path)]))
                except Exception as e:
                    logger.warning(f"带图发送失败，回退到纯文本: {e}")
                    yield event.plain_result(info)
            else:
                msg = info
                if show_cover and video['thumbnail'] and not img_path:
                    msg += "\n(封面图下载失败)"
                yield event.plain_result(msg)
                    
        except MissAVFetchError as e:
            logger.error(f"所有镜像均不可用: {e}")
            await self._react_result(event, found=False, automatic=automatic)
            if not automatic:
                yield event.plain_result("所有镜像都不可用，请检查代理或更新「镜像域名」配置")
        except Exception as e:
            logger.error(f"获取视频信息失败: {e}")
            await self._react_result(event, found=False, automatic=automatic)
            if not automatic:
                yield event.plain_result(f"获取失败: {e}")

    @filter.command("missavsearch", alias={"搜av"})
    async def search_videos(self, event: AstrMessageEvent, query: str = ""):
        """搜索视频"""
        if not query:
            yield event.plain_result("请提供搜索关键词，例如: /missavsearch 关键词")
            return
        self._clean_cache()
        try:
            results = await self._search(query, 10)
            if results:
                lines = [f"{r['id']} - {r['title']}" for r in results]
                yield event.plain_result("搜索结果:\n" + "\n".join(lines))
            else:
                yield event.plain_result("未找到结果")
        except Exception as e:
            logger.error(f"搜索失败: {e}")
            yield event.plain_result(f"搜索失败: {e}")

    async def terminate(self):
        self._clean_cache(max_age=None)
