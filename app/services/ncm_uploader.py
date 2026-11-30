from __future__ import annotations

import asyncio
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from playwright.async_api import async_playwright, BrowserContext, Frame, Page, Playwright

from app.config import BROWSER_PROFILE_DIR, ensure_dirs
from app.models import AlbumUploadPayload, ArtistBinding, TrackMeta

ADD_ALBUM_URL = "https://music.163.com/#/wiki/add-album"


def _detect_preferred_channels() -> Tuple[Optional[str], ...]:
    """Read Windows default browser from Registry so Edge users get Edge and Chrome users get Chrome."""
    if sys.platform == "win32":
        try:
            import winreg
            key_path = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                prog_id, _ = winreg.QueryValueEx(k, "ProgId")
                pid = str(prog_id or "").lower()
                if "chrome" in pid and "edge" not in pid:
                    return ("chrome", "msedge", None)
                if "edge" in pid:
                    return ("msedge", "chrome", None)
        except Exception:
            pass
        return ("msedge", "chrome", None)
    return ("chrome", "msedge", None)


@dataclass
class UploadJobState:
    status: str = "idle"  # idle / launching / waiting_login / filling / ready_for_review / error
    progress: int = 0
    logs: List[str] = field(default_factory=list)
    error: Optional[str] = None

    def log(self, msg: str, progress: Optional[int] = None) -> None:
        self.logs.append(msg)
        if progress is not None:
            self.progress = progress


class NcmUploaderManager:
    def __init__(self) -> None:
        self._pw: Optional[Playwright] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self.state = UploadJobState()
        self._lock = asyncio.Lock()

    async def _ensure_browser(self) -> Page:
        ensure_dirs()
        if self._context is not None:
            try:
                pages = self._context.pages
                if pages and not pages[0].is_closed():
                    self._page = pages[0]
                    return self._page
            except Exception:
                self._context = None

        if self._pw is None:
            self._pw = await async_playwright().start()

        # Prefer the user's Windows default browser (Edge or Chrome)
        launch_errors = []
        used_channel = None
        for channel in _detect_preferred_channels():
            try:
                kwargs = {
                    "user_data_dir": str(BROWSER_PROFILE_DIR),
                    "headless": False,
                    "viewport": {"width": 1280, "height": 900},
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if channel:
                    kwargs["channel"] = channel
                self._context = await self._pw.chromium.launch_persistent_context(**kwargs)
                used_channel = channel or "chromium"
                break
            except Exception as e:
                launch_errors.append(f"{channel or 'chromium'}: {e}")

        if self._context is None:
            raise RuntimeError(
                "无法启动浏览器，请安装 Edge/Chrome 或执行 `playwright install chromium`。详情: "
                + "; ".join(launch_errors)
            )

        browser_label = {"msedge": "Microsoft Edge", "chrome": "Google Chrome"}.get(
            used_channel, "Chromium"
        )
        self.state.log(f"已启动独立 {browser_label} 窗口（与日常浏览器隔离，不抢键鼠）")
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        return self._page

    async def open_login_page(self) -> dict:
        async with self._lock:
            self.state = UploadJobState(status="waiting_login", progress=0)
            self.state.log("正在打开网易云专辑上传页面（首次使用请登录，登录态会自动保存）...")
            page = await self._ensure_browser()
            await page.goto(ADD_ALBUM_URL, wait_until="domcontentloaded", timeout=30000)
            self.state.log("页面已打开。若尚未登录，请在该窗口内完成登录；登录态会自动保存在本地。")
            return self.get_status()

    def get_status(self) -> dict:
        return {
            "status": self.state.status,
            "progress": self.state.progress,
            "logs": self.state.logs[-80:],
            "error": self.state.error,
        }

    async def _find_upload_form_frame(self, page: Page, wait_sec: float = 12.0) -> Tuple[Optional[Frame], str]:
        """Wait for NetEase's SPA / iframe#g_iframe to finish rendering the add-album form."""
        deadline = asyncio.get_event_loop().time() + wait_sec
        last_diag = ""

        while asyncio.get_event_loop().time() < deadline:
            # Check all open pages in case user switched/opened a tab
            candidate_pages = [page]
            if self._context:
                for p in self._context.pages:
                    if not p.is_closed() and p not in candidate_pages:
                        candidate_pages.append(p)

            for p in candidate_pages:
                frames_to_check: List[Frame] = list(p.frames)
                try:
                    iframe_el = await p.query_selector("iframe#g_iframe")
                    if iframe_el:
                        cf = await iframe_el.content_frame()
                        if cf and cf not in frames_to_check:
                            frames_to_check.insert(0, cf)
                except Exception:
                    pass

                for fr in frames_to_check:
                    try:
                        # Direct DOM element check (most reliable, works regardless of text layout)
                        if await fr.locator("#albumName, input[name='albumName'], #songs, #source").count() > 0:
                            return fr, "ok"
                        txt = await fr.evaluate("() => document.body ? document.body.innerText : ''")
                        if txt:
                            if ("专辑名" in txt and "发行公司" in txt) or ("专辑图片" in txt and "歌曲列表" in txt):
                                return fr, "ok"
                            if "wiki/add-album" in (fr.url or "") or fr.name == "contentFrame":
                                snippet = txt.strip().replace("\n", " ")[:80]
                                last_diag = f"url={fr.url}, text={snippet}"
                    except Exception:
                        continue

            await asyncio.sleep(0.5)

        return None, last_diag

    async def _fill_text_by_label(self, frame: Frame, label_text: str, value: str) -> bool:
        if not value:
            return True
        direct_id_map = {
            "专辑名": ["#albumName", "input[name='albumName']"],
            "发行时间": ["#publishTime", "input[id='publishTime']"],
            "资料来源": ["#source", "textarea#source", "textarea[placeholder*='多个内容']"],
        }
        selectors = list(direct_id_map.get(label_text, [])) + [
            f"xpath=//*[contains(normalize-space(text()), '{label_text}')]/ancestor::div[contains(@class,'ant-form-item') or contains(@class,'form-item')][1]//input[not(@type='hidden') and not(@type='file')]",
            f"xpath=//*[contains(normalize-space(text()), '{label_text}')]/ancestor::div[contains(@class,'ant-form-item') or contains(@class,'form-item')][1]//textarea",
            f"xpath=//*[contains(normalize-space(text()), '{label_text}')]/following::input[1]",
            f"xpath=//*[contains(normalize-space(text()), '{label_text}')]/following::textarea[1]",
        ]
        for sel in selectors:
            try:
                loc = frame.locator(sel).first
                if await loc.count() > 0 and await loc.is_visible():
                    await loc.click(timeout=3000)
                    await loc.fill(value, timeout=3000)
                    if label_text == "发行时间":
                        await loc.press("Enter")
                        await asyncio.sleep(0.3)
                    return True
            except Exception:
                continue
        return False

    async def _select_dropdown_by_label(self, frame: Frame, label_text: str, option_text: str) -> bool:
        if not option_text:
            return True
        direct_select_map = {
            "语种": "#language",
            "曲风": "#songTags",
        }
        try:
            trigger = None
            direct_id = direct_select_map.get(label_text)
            if direct_id:
                cand = frame.locator(
                    f"xpath=//*[@id='{direct_id.lstrip('#')}']/ancestor::div[contains(@class,'ant-select')][1]//div[contains(@class,'ant-select-selector')]"
                ).first
                if await cand.count() > 0:
                    trigger = cand
            if trigger is None:
                trigger = frame.locator(
                    f"xpath=//*[contains(normalize-space(text()), '{label_text}')]/ancestor::div[contains(@class,'ant-form-item') or contains(@class,'form-item')][1]//*[contains(@class,'ant-select-selector') or @role='combobox']"
                ).first
            if await trigger.count() == 0:
                return False
            await trigger.click(timeout=4000)
            await asyncio.sleep(0.45)
            opt = frame.locator(
                f"xpath=//*[contains(@class,'ant-select-item-option') and normalize-space(.)='{option_text}']"
            ).first
            if await opt.count() == 0:
                opt = frame.locator(
                    f"xpath=//*[contains(@class,'ant-select-item-option') and contains(normalize-space(.), '{option_text}')]"
                ).first
            if await opt.count() > 0:
                await opt.click(timeout=4000)
                await asyncio.sleep(0.25)
                return True
        except Exception:
            pass
        return False

    async def _fill_artist_field(self, frame: Frame, artists: List[ArtistBinding]) -> bool:
        if not artists:
            return True
        try:
            inp = frame.locator("#artistIds, #artistRepVos").first
            if await inp.count() == 0:
                inp = frame.locator(
                    "xpath=//*[contains(normalize-space(text()), '专辑艺人')]/ancestor::div[contains(@class,'ant-form-item') or contains(@class,'form-item')][1]//input"
                ).first
            if await inp.count() == 0:
                return False

            for art in artists:
                keyword = art.ncm_id if (art.ncm_id and not art.unlinked) else art.name
                if not keyword:
                    continue
                await inp.click(timeout=3000)
                await inp.fill("")
                await inp.type(keyword, delay=30)
                await asyncio.sleep(0.9)

                if art.ncm_id and not art.unlinked:
                    # Prefer clicking the first matched artist card in dropdown
                    card = frame.locator(
                        "xpath=//*[contains(@class,'artist') or contains(@class,'dropdown') or contains(@class,'popover')]//img/ancestor::*[self::div or self::li][1]"
                    ).first
                    if await card.count() > 0 and await card.is_visible():
                        await card.click(timeout=3000)
                        await asyncio.sleep(0.3)
                        continue
                # Fallback / unlinked plain text: press Enter
                await inp.press("Enter")
                await asyncio.sleep(0.3)
            return True
        except Exception:
            return False

    async def _confirm_cover_crop_modal(self, frame: Frame, timeout_sec: float = 15.0) -> bool:
        """Wait for NetEase's '编辑专辑照片' cropper modal + Cropper.js image to load, then click 确定 and verify close."""
        js_check_ready = """
        () => {
            const isVis = (el) => {
                if (!el) return false;
                const s = window.getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0 && r.width > 50 && r.height > 50;
            };
            let modal = Array.from(document.querySelectorAll('.ant-modal, [role="dialog"]')).find(isVis);
            if (!modal) {
                const titleEl = Array.from(document.querySelectorAll('*')).find(
                    (el) => el.children.length === 0 && (el.innerText || '').trim() === '编辑专辑照片' && isVis(el)
                );
                if (titleEl) modal = titleEl.closest('.ant-modal, [role="dialog"]') || titleEl.parentElement?.parentElement;
            }
            if (!modal) return { state: 'no_modal' };
            const cropper = modal.querySelector('.cropper-container');
            const cropImg = modal.querySelector('.cropper-canvas img, .cropper-view-box img, img');
            if (!cropper) return { state: 'waiting_cropper' };
            if (!cropImg || !cropImg.complete || !cropImg.naturalWidth) return { state: 'loading_img' };
            const btns = Array.from(modal.querySelectorAll('button')).map((b) => (b.innerText || '').trim());
            return { state: 'ready', btns };
        }
        """
        js_click_confirm = """
        () => {
            const isVis = (el) => {
                if (!el) return false;
                const s = window.getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 20 && r.height > 20;
            };
            const modal = Array.from(document.querySelectorAll('.ant-modal, [role="dialog"]')).find(isVis);
            if (!modal) return 'closed';
            let btn = modal.querySelector('.ant-modal-footer .ant-btn-primary, .ant-btn-primary');
            if (!btn || !isVis(btn)) {
                btn = Array.from(modal.querySelectorAll('button, [role="button"]')).find(
                    (b) => isVis(b) && /^\\s*确\\s*定\\s*$/.test((b.innerText || '').trim())
                );
            }
            if (!btn || btn.disabled) return 'no_btn';
            btn.click();
            return 'clicked';
        }
        """

        targets: List[Frame] = [frame]
        if frame.page:
            for fr in frame.page.frames:
                if fr not in targets:
                    targets.append(fr)

        # Phase 1: Wait for modal + Cropper.js image to fully mount
        deadline = asyncio.get_event_loop().time() + timeout_sec
        ready_target: Optional[Frame] = None
        last_state = "no_modal"
        while asyncio.get_event_loop().time() < deadline:
            for tgt in targets:
                try:
                    info = await tgt.evaluate(js_check_ready)
                    st = info.get("state") if isinstance(info, dict) else "unknown"
                    if st != "no_modal":
                        last_state = st
                    if st == "ready":
                        ready_target = tgt
                        break
                except Exception:
                    continue
            if ready_target:
                break
            await asyncio.sleep(0.35)

        if not ready_target:
            self.state.log(f"  [裁剪弹窗调试] 未等到图片裁切就绪 (last_state={last_state})")
            return False

        # Give Cropper.js a moment to finish laying out the 1:1 selection box
        await asyncio.sleep(0.6)

        # Phase 2: Click 确定 (Playwright native click + JS fallback) and retry until modal closes
        for attempt in range(4):
            try:
                modal_loc = ready_target.locator(".ant-modal:visible, [role='dialog']:visible").first
                confirm_btn = modal_loc.locator(".ant-modal-footer .ant-btn-primary, .ant-btn-primary").first
                if await confirm_btn.count() == 0 or not await confirm_btn.is_visible():
                    confirm_btn = modal_loc.locator("button").filter(has_text=re.compile(r"^\s*确\s*定\s*$")).last
                if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                    await confirm_btn.click(timeout=3000)
                else:
                    await ready_target.evaluate(js_click_confirm)
            except Exception:
                try:
                    await ready_target.evaluate(js_click_confirm)
                except Exception:
                    pass

            # Poll up to 2.0s to see if the modal closed after this click
            for _ in range(7):
                await asyncio.sleep(0.3)
                try:
                    info = await ready_target.evaluate(js_check_ready)
                    if isinstance(info, dict) and info.get("state") == "no_modal":
                        await asyncio.sleep(0.5)
                        return True
                except Exception:
                    return True

        self.state.log("  [裁剪弹窗调试] 已尝试点击「确定」但弹窗仍未关闭，请手动点一下确定")
        return False

    async def _upload_cover(self, frame: Frame, cover_path: Optional[str]) -> bool:
        if not cover_path or not Path(cover_path).exists():
            return False
        uploaded = False
        try:
            for sel in (
                "[class*='imgContainer___'] input[type='file'][accept*='.jpg']",
                "[class*='imgContainer___'] input[type='file'][accept*='.png']",
                "input[type='file'][accept*='.jpg,.png']",
                "input[type='file'][accept*='image']",
            ):
                file_inp = frame.locator(sel).first
                if await file_inp.count() > 0:
                    await file_inp.set_input_files(cover_path)
                    uploaded = True
                    break
            if not uploaded:
                # Fallback via file chooser on "添加图片" button
                btn = frame.get_by_text("添加图片").first
                if await btn.count() > 0:
                    async with frame.page.expect_file_chooser(timeout=5000) as fc_info:
                        await btn.click()
                    fc = await fc_info.value
                    await fc.set_files(cover_path)
                    uploaded = True
        except Exception:
            return False

        if not uploaded:
            return False

        # Automatically click "确定" in the '编辑专辑照片' 1:1 crop modal
        await asyncio.sleep(0.6)
        confirmed = await self._confirm_cover_crop_modal(frame)
        if confirmed:
            self.state.log("已自动确认「编辑专辑照片」1:1 裁剪弹窗")
        else:
            self.state.log("封面已注入（未检测到裁剪弹窗或需手动点一下确定）")
        return True

    async def _upload_disc_tracks(
        self, frame: Frame, disc_idx: int, tracks: List[TrackMeta]
    ) -> None:
        # Ensure enough discs exist on page
        if disc_idx > 1:
            add_disc_btn = frame.get_by_text("添加光盘").first
            if await add_disc_btn.count() > 0:
                await add_disc_btn.click()
                await asyncio.sleep(0.6)

        # Find the "批量上传歌曲" button corresponding to this disc (0-based index)
        batch_btns = frame.get_by_text("批量上传歌曲")
        btn_count = await batch_btns.count()
        target_btn = batch_btns.nth(min(disc_idx - 1, max(0, btn_count - 1)))

        # Upload sequentially one-by-one via file chooser to guarantee strict track ordering
        for t in tracks:
            if not t.file_path or not Path(t.file_path).exists():
                self.state.log(f"  [跳过] Disc {disc_idx:02d} #{t.track_number} {t.title}（无本地音频文件）")
                continue
            try:
                async with frame.page.expect_file_chooser(timeout=8000) as fc_info:
                    await target_btn.click()
                fc = await fc_info.value
                await fc.set_files(t.file_path)
                self.state.log(f"  已注入音频: Disc {disc_idx:02d} #{t.track_number:02d} {t.title}")
                await asyncio.sleep(1.2)
            except Exception as e:
                self.state.log(f"  [提示] 上传 {t.title} 时需手动确认: {e}")

    async def start_autofill(self, payload: AlbumUploadPayload) -> dict:
        if self.state.status in ("launching", "filling"):
            return self.get_status()
        asyncio.create_task(self._run_autofill(payload))
        await asyncio.sleep(0.1)
        return self.get_status()

    async def _run_autofill(self, payload: AlbumUploadPayload) -> None:
        async with self._lock:
            self.state = UploadJobState(status="launching", progress=5)
            self.state.log("正在启动独立后台浏览器窗口（不占用鼠标键盘）...", 5)
            try:
                page = await self._ensure_browser()
                # Check if the upload form is ALREADY open and ready on the current page
                frame, diag = await self._find_upload_form_frame(page, wait_sec=2.0)
                if frame is None:
                    self.state.log(f"正在打开网易云新专辑页面: {ADD_ALBUM_URL}", 12)
                    await page.goto(ADD_ALBUM_URL, wait_until="domcontentloaded", timeout=30000)
                    self.state.log("等待网易云上传表单加载完成...", 15)
                    frame, diag = await self._find_upload_form_frame(page, wait_sec=14.0)

                if frame is None:
                    self.state.status = "waiting_login"
                    self.state.log(
                        "未检测到专辑上传表单（可能尚未登录网易云音乐，或页面尚未加载完毕）。"
                        "请在弹出的浏览器窗口中确认已登录并看到「新专辑」表单，然后再点击一次“开始后台自动填表”。"
                        + (f" [调试信息: {diag}]" if diag else ""),
                        15,
                    )
                    return

                self.state.status = "filling"
                self.state.log("开始按顺序填写专辑基础信息（先填艺人/语种/曲风，再传歌曲）...", 20)

                # 1. Basic fields BEFORE audio upload
                ok_title = await self._fill_text_by_label(frame, "专辑名", payload.title)
                self.state.log(f"专辑名: {payload.title} ({'OK' if ok_title else '需人工核对'})", 25)

                if payload.subtitle:
                    await self._fill_text_by_label(frame, "副标题", payload.subtitle)
                if payload.translated_title:
                    await self._fill_text_by_label(frame, "翻译名", payload.translated_title)

                ok_type = await self._select_dropdown_by_label(frame, "类型", payload.album_type)
                self.state.log(f"专辑类型: {payload.album_type} ({'OK' if ok_type else '需人工核对'})", 32)

                ok_art = await self._fill_artist_field(frame, payload.artists)
                art_desc = ", ".join(
                    f"{a.name}({a.ncm_id or '纯文本'})" for a in payload.artists
                )
                self.state.log(f"专辑艺人: {art_desc} ({'OK' if ok_art else '需人工核对'})", 40)

                if payload.company:
                    ok_co = await self._fill_text_by_label(frame, "发行公司", payload.company)
                    self.state.log(f"发行公司: {payload.company} ({'OK' if ok_co else '需人工核对'})", 46)

                if payload.release_date:
                    ok_dt = await self._fill_text_by_label(frame, "发行时间", payload.release_date)
                    self.state.log(f"发行时间: {payload.release_date} ({'OK' if ok_dt else '需人工核对'})", 52)

                if payload.language:
                    ok_lang = await self._select_dropdown_by_label(frame, "语种", payload.language)
                    self.state.log(f"语种: {payload.language} ({'OK' if ok_lang else '需人工核对'})", 58)

                for g in payload.genres:
                    await self._select_dropdown_by_label(frame, "曲风", g)
                try:
                    await frame.page.keyboard.press("Escape")
                except Exception:
                    pass
                self.state.log(f"曲风: {', '.join(payload.genres)}", 62)

                if payload.description:
                    await self._fill_text_by_label(frame, "专辑介绍", payload.description)

                # 2. Cover upload
                if payload.cover_path:
                    ok_cov = await self._upload_cover(frame, payload.cover_path)
                    self.state.log(f"封面上传: {'OK' if ok_cov else '需手动选择处理好的封面文件'}", 70)

                # 3. Tracks by disc
                if payload.tracks:
                    discs: Dict[int, List[TrackMeta]] = defaultdict(list)
                    for t in sorted(payload.tracks, key=lambda x: (x.disc, x.track_number)):
                        discs[t.disc].append(t)
                    total_discs = len(discs)
                    for idx, disc_num in enumerate(sorted(discs.keys()), start=1):
                        self.state.log(f"正在处理 Disc {disc_num:02d}（共 {len(discs[disc_num])} 首）...", 70 + int(20 * idx / max(1, total_discs)))
                        await self._upload_disc_tracks(frame, disc_num, discs[disc_num])

                # 4. Sources & remark
                if payload.sources:
                    src_text = "\n".join(s.strip() for s in payload.sources if s.strip())
                    ok_src = await self._fill_text_by_label(frame, "资料来源", src_text)
                    self.state.log(f"资料来源已填入 ({'OK' if ok_src else '需人工核对'})", 95)

                if payload.remark:
                    await self._fill_text_by_label(frame, "补充备注", payload.remark)

                self.state.status = "ready_for_review"
                self.state.log(
                    "自动填表完成！已停在【提交审核】之前，请切换到网易云浏览器窗口核对曲目名/单曲艺人/封面无误后手动提交。",
                    100,
                )
            except Exception as e:
                self.state.status = "error"
                self.state.error = str(e)
                self.state.log(f"自动填表遇到异常: {e}")


uploader_manager = NcmUploaderManager()
