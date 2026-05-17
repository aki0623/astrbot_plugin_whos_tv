import asyncio
import json
import mimetypes
import re
from html import unescape
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register


DEFAULT_BASE_URL = "https://whos.tv"


@dataclass(slots=True)
class WhosResult:
    title: str
    url: str
    thumbnail_url: str = ""

    @property
    def code(self) -> str:
        text = f"{self.title} {self.url}"
        patterns = (
            r"\bFC2[-_\s]*(?:PPV[-_\s]*)?(\d{5,8})\b",
            r"\b([A-Z]{2,10})[-_\s]?(\d{2,6})\b",
        )
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if not match:
                continue
            if pattern.startswith(r"\bFC2"):
                return f"FC2-PPV-{match.group(1)}"
            return f"{match.group(1).upper()}-{match.group(2)}"
        return ""


@register(
    "astrbot_plugin_whos_tv",
    "aki",
    "上传截图到 whos.tv 识别影片，并把匹配结果返回到聊天。",
    "1.0.0",
)
class WhosTvPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}

    @filter.command("whos_search")
    async def whos_search(self, event: AstrMessageEvent):
        """发送图片并带上 whos_search，上传到 whos.tv 搜索影片。"""
        event.stop_event()
        image = self._find_image(event)
        if image is None:
            yield event.plain_result("请把截图和命令一起发：koha whos_search + 图片。")
            return

        try:
            image_path = await image.convert_to_file_path()
            if not image_path:
                yield event.plain_result("没有拿到图片文件路径，换成直接发送图片再试一次。")
                return

            await self.context.send_message(
                event.unified_msg_origin,
                MessageChain(chain=[Comp.Plain("开始上传截图到 whos.tv 搜索，稍等一下。")]),
            )

            result_url = await self._upload_image(Path(image_path))
            html, results, waited_seconds, final_url = await self._wait_for_results(result_url)
            await self.context.send_message(
                event.unified_msg_origin,
                MessageChain(chain=[Comp.Plain(self._format_reply(final_url, results, waited_seconds))]),
            )
        except httpx.HTTPStatusError as exc:
            logger.exception("whos.tv HTTP 请求失败")
            detail = self._status_help(exc.response.status_code)
            await self.context.send_message(
                event.unified_msg_origin,
                MessageChain(chain=[Comp.Plain(f"whos.tv 请求失败：HTTP {exc.response.status_code}。{detail}")]),
            )
        except Exception as exc:
            logger.exception("whos.tv 搜索失败")
            await self.context.send_message(
                event.unified_msg_origin,
                MessageChain(chain=[Comp.Plain(f"whos.tv 搜索失败：{exc}")]),
            )

    @filter.command("whos_test_parse")
    async def whos_test_parse(self, event: AstrMessageEvent):
        """测试解析一个公开 whos.tv 搜索结果页。"""
        event.stop_event()
        try:
            test_url = str(
                self.config.get("test_result_url")
                or "https://whos.tv/search-img/69e52402b9b06"
            )
            html = await self._fetch_html(test_url)
            results = self._parse_results(html, test_url)
            yield event.plain_result(self._format_reply(test_url, results, 0.0))
        except Exception as exc:
            logger.exception("whos.tv 解析测试失败")
            yield event.plain_result(f"whos.tv 解析测试失败：{exc}")

    def _find_image(self, event: AstrMessageEvent) -> Comp.Image | None:
        messages = getattr(event.message_obj, "message", []) or []
        for comp in messages:
            image = self._extract_image(comp)
            if image is not None:
                return image
        return None

    def _extract_image(self, comp: Any) -> Comp.Image | None:
        if isinstance(comp, Comp.Image):
            return comp
        reply_chain = getattr(comp, "chain", None)
        if reply_chain:
            for child in reply_chain:
                image = self._extract_image(child)
                if image is not None:
                    return image
        return None

    async def _upload_image(self, image_path: Path) -> str:
        if not image_path.exists():
            raise FileNotFoundError(f"图片文件不存在：{image_path}")

        base_url = self._base_url()
        upload_url = urljoin(base_url, "/upload-search")
        headers = self._headers(referer=base_url + "/")
        timeout = self._timeout()

        mime = mimetypes.guess_type(str(image_path))[0] or "application/octet-stream"
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            with image_path.open("rb") as file_obj:
                files = {"file": (image_path.name, file_obj, mime)}
                response = await client.post(upload_url, headers=headers, files=files)
            response.raise_for_status()

        result_url = self._parse_upload_response(response.text, base_url)
        if not result_url:
            raise RuntimeError(f"上传成功但没有拿到结果页地址：{response.text[:200]}")
        return self._normalize_result_url(result_url)

    async def _fetch_html(self, url: str) -> str:
        async with httpx.AsyncClient(timeout=self._timeout(), follow_redirects=True) as client:
            response = await client.get(url, headers=self._headers(referer=self._base_url() + "/"))
            response.raise_for_status()
            return response.text

    async def _wait_for_results(self, result_url: str) -> tuple[str, list[WhosResult], float, str]:
        max_wait = self._poll_max_wait()
        interval = self._poll_interval()
        waited = 0.0
        last_html = ""
        last_results: list[WhosResult] = []
        current_url = result_url

        while True:
            if self._is_wait_url(current_url):
                status_url = self._status_url_from_wait_url(current_url)
                status_text = (await self._fetch_html(status_url)).strip().strip('"').strip("'")
                if status_text and not self._looks_like_queue_position(status_text):
                    current_url = self._normalize_result_url(urljoin(self._base_url(), status_text))
                else:
                    last_html = ""
                    last_results = []
            else:
                last_html = await self._fetch_html(current_url)
                last_results = self._parse_results(last_html, current_url)

            if last_results:
                return last_html, last_results, waited, current_url
            if waited >= max_wait:
                return last_html, last_results, waited, current_url

            sleep_seconds = min(interval, max_wait - waited)
            if sleep_seconds <= 0:
                return last_html, last_results, waited, current_url
            await asyncio.sleep(sleep_seconds)
            waited += sleep_seconds

    def _parse_results(self, html: str, result_url: str) -> list[WhosResult]:
        results = self._parse_json_ld(html)
        if not results:
            results = self._parse_result_cards(html, result_url)
        return self._dedupe(results)[: self._max_results()]

    def _parse_json_ld(self, html: str) -> list[WhosResult]:
        results: list[WhosResult] = []
        pattern = re.compile(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            re.IGNORECASE | re.DOTALL,
        )
        for match in pattern.finditer(html):
            raw = unescape(match.group(1)).strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("@type") == "SearchResultsPage":
                entities = data.get("mainEntity") or []
                if isinstance(entities, dict):
                    entities = [entities]
                for item in entities:
                    if not isinstance(item, dict):
                        continue
                    title = self._clean_text(str(item.get("name") or ""))
                    url = str(item.get("url") or "")
                    thumbnail = str(item.get("thumbnailUrl") or item.get("contentUrl") or "")
                    if title and url:
                        results.append(WhosResult(title=title, url=url, thumbnail_url=thumbnail))
        return results

    def _parse_result_cards(self, html: str, result_url: str) -> list[WhosResult]:
        results: list[WhosResult] = []
        base_url = self._base_url()
        seen: set[str] = set()
        for match in re.finditer(
            r'<a\b[^>]*href=["\'](?P<href>/videos/[^"\']+)["\'][^>]*>(?P<body>.*?)</a>',
            html,
            re.IGNORECASE | re.DOTALL,
        ):
            href = unescape(match.group("href"))
            if href in seen:
                continue
            seen.add(href)
            title = self._clean_text(re.sub(r"<[^>]+>", " ", unescape(match.group("body"))))
            if not title or len(title) < 5:
                slug = href.rsplit("/", 1)[-1]
                title = slug.upper()
            if title:
                results.append(
                    WhosResult(
                        title=title,
                        url=urljoin(base_url, href),
                    )
                )

        return results

    def _parse_upload_response(self, text: str, base_url: str) -> str:
        value = text.strip()
        if not value:
            return ""
        if value.lower().startswith("<!doctype") or value.lower().startswith("<html"):
            raise RuntimeError("whos.tv 返回了网页而不是搜索结果地址，可能需要登录 Cookie 或账号积分不足。")

        try:
            data = json.loads(value)
        except json.JSONDecodeError:
            data = None

        if isinstance(data, str):
            value = data.strip()
        elif isinstance(data, dict):
            for key in ("url", "redirect", "redirect_url", "location", "data"):
                candidate = data.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    value = candidate.strip()
                    break

        value = value.strip().strip('"').strip("'")
        if value.lower().startswith("<!doctype") or value.lower().startswith("<html"):
            raise RuntimeError("whos.tv 返回了网页而不是搜索结果地址，可能需要登录 Cookie 或账号积分不足。")
        return urljoin(base_url, value)

    def _normalize_result_url(self, result_url: str) -> str:
        parts = urlsplit(result_url)
        if "/search-img/" not in parts.path:
            return result_url
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if query.get("g") == "1":
            return result_url
        query["g"] = "1"
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))

    def _is_wait_url(self, url: str) -> bool:
        return "/search-wait/" in urlsplit(url).path

    def _status_url_from_wait_url(self, wait_url: str) -> str:
        parts = urlsplit(wait_url)
        status_path = parts.path.replace("/search-wait/", "/search-status/", 1)
        return urlunsplit((parts.scheme, parts.netloc, status_path, "", ""))

    def _looks_like_queue_position(self, text: str) -> bool:
        try:
            int(text)
            return True
        except ValueError:
            return False

    def _format_reply(self, result_url: str, results: list[WhosResult], waited_seconds: float = 0.0) -> str:
        if not results:
            return (
                "whos.tv 没有解析到匹配影片。\n"
                f"已等待：{waited_seconds:.0f} 秒\n"
                f"结果页：{result_url}\n"
                "如果你打开结果页后过一会儿有结果，调大插件配置里的 poll_max_wait。"
            )

        lines = [
            f"whos.tv 识别完成，匹配到 {len(results)} 条结果：",
        ]
        if waited_seconds >= 1:
            lines.append(f"等待识别：{waited_seconds:.0f} 秒")
        if self._include_result_url():
            lines.append(f"结果页：{result_url}")
        for index, item in enumerate(results, 1):
            code = item.code or "未识别番号"
            title = self._shorten(item.title, self._title_max_length())
            lines.append(f"\n{index}. {code}")
            if self._include_title():
                lines.append(f"标题：{title}")
            if self._include_video_url():
                lines.append(f"链接：{item.url}")
            if item.thumbnail_url and self._include_thumbnail_url():
                lines.append(f"匹配帧：{item.thumbnail_url}")
        return "\n".join(lines)

    def _dedupe(self, results: list[WhosResult]) -> list[WhosResult]:
        deduped: list[WhosResult] = []
        seen: set[str] = set()
        for item in results:
            key = item.url or item.title
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        return deduped

    def _headers(self, referer: str) -> dict[str, str]:
        headers = {
            "User-Agent": str(
                self.config.get("user_agent")
                or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
            "Referer": referer,
        }
        cookie = str(self.config.get("whos_cookie") or "").strip()
        if cookie:
            headers["Cookie"] = cookie
        return headers

    def _status_help(self, status_code: int) -> str:
        if status_code in (401, 403):
            return "可能需要登录 whos.tv，或账号积分不足；请在插件配置里填 whos_cookie。"
        if status_code == 429:
            return "请求太频繁了，等一会儿再试。"
        return "可以先用 whos_test_parse 测试解析是否正常。"

    def _base_url(self) -> str:
        return str(self.config.get("base_url") or DEFAULT_BASE_URL).rstrip("/")

    def _timeout(self) -> float:
        try:
            return max(5.0, float(self.config.get("request_timeout", 45.0)))
        except (TypeError, ValueError):
            return 45.0

    def _poll_max_wait(self) -> float:
        try:
            return min(180.0, max(5.0, float(self.config.get("poll_max_wait", 90.0))))
        except (TypeError, ValueError):
            return 90.0

    def _poll_interval(self) -> float:
        try:
            return min(10.0, max(1.0, float(self.config.get("poll_interval", 3.0))))
        except (TypeError, ValueError):
            return 3.0

    def _max_results(self) -> int:
        try:
            return min(20, max(1, int(self.config.get("max_results", 1))))
        except (TypeError, ValueError):
            return 1

    def _title_max_length(self) -> int:
        try:
            return min(300, max(30, int(self.config.get("title_max_length", 120))))
        except (TypeError, ValueError):
            return 120

    def _include_thumbnail_url(self) -> bool:
        return bool(self.config.get("include_thumbnail_url", False))

    def _include_result_url(self) -> bool:
        return bool(self.config.get("include_result_url", False))

    def _include_video_url(self) -> bool:
        return bool(self.config.get("include_video_url", False))

    def _include_title(self) -> bool:
        return bool(self.config.get("include_title", True))

    def _clean_text(self, text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    def _shorten(self, text: str, max_length: int) -> str:
        if len(text) <= max_length:
            return text
        return text[: max_length - 1].rstrip() + "…"
