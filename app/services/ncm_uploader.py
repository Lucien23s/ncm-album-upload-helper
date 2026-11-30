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

    async def _center_scroll(self, loc) -> None:
        """Scroll element to center of viewport so NetEase's fixed #g-topbar and .g-btmbar never intercept clicks."""
        try:
            await loc.evaluate("el => el.scrollIntoView({ block: 'center', inline: 'nearest' })")
            await asyncio.sleep(0.15)
        except Exception:
            pass

    async def _find_select_selector_by_label(self, frame: Frame, label_text: str, fallback_ids: List[str]) -> Optional[str]:
        """Resolve the exact Ant Design v4/v3 .ant-select-selector via <label for=...> or form-item ancestor.
        Tags the matched element with a temporary data attribute so Playwright can click it cleanly.
        """
        js_tag_trigger = """
        ({ labelText, fallbackIds }) => {
            document.querySelectorAll('[data-ncm-helper-target]').forEach((el) => el.removeAttribute('data-ncm-helper-target'));
            const mark = (el) => {
                if (!el) return null;
                const sel = el.closest('.ant-select') || el;
                const trigger = sel.querySelector('.ant-select-selector, .ant-select-selection') || sel;
                trigger.setAttribute('data-ncm-helper-target', '1');
                return {
                    tag: trigger.tagName,
                    cls: trigger.className,
                    inputId: (sel.querySelector('input') || {}).id || '',
                };
            };

            // 1. Exact <label> match -> follow htmlFor (Ant Design v4 always sets <label for="fieldId">)
            const labels = Array.from(document.querySelectorAll('label'));
            const lbl = labels.find((l) => {
                const t = (l.innerText || l.textContent || '').replace(/[*：:\s]/g, '');
                return t === labelText;
            }) || labels.find((l) => (l.innerText || '').includes(labelText));

            if (lbl) {
                const forId = lbl.getAttribute('for');
                if (forId) {
                    const target = document.getElementById(forId);
                    if (target) return mark(target);
                }
                const formItem = lbl.closest('.ant-form-item, .ant-row, [class*="form-item"]');
                if (formItem) {
                    const sel = formItem.querySelector('.ant-select');
                    if (sel) return mark(sel);
                }
            }

            // 2. Fallback by known element IDs
            for (const fid of fallbackIds || []) {
                const el = document.getElementById(fid);
                if (el) return mark(el);
            }
            return null;
        }
        """
        try:
            info = await frame.evaluate(js_tag_trigger, {"labelText": label_text, "fallbackIds": fallback_ids})
            if info:
                return "[data-ncm-helper-target='1']"
        except Exception:
            pass
        return None

    async def _fill_text_by_label(self, frame: Frame, label_text: str, value: str) -> bool:
        if not value:
            return True
        direct_id_map = {
            "专辑名": ["#albumName", "input[name='albumName']"],
            "发行时间": ["#publishTime", "input[id='publishTime']", "#publishTime input"],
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
                    await self._center_scroll(loc)
                    await loc.click(timeout=3000)
                    await loc.fill(value, timeout=3000)
                    if label_text == "发行时间":
                        await asyncio.sleep(0.35)
                        # In Ant Design v4 DatePicker, click the matching calendar cell <td title="YYYY-MM-DD">
                        # so React Form commits the real Date/Moment object cleanly (NEVER press Escape, which cancels it!).
                        js_pick_date = """
                        (dateStr) => {
                            const isVis = (el) => {
                                if (!el) return false;
                                const s = window.getComputedStyle(el);
                                const r = el.getBoundingClientRect();
                                return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 10 && r.height > 10;
                            };
                            const dd = Array.from(document.querySelectorAll('.ant-picker-dropdown')).find(isVis);
                            if (!dd) return false;
                            const cell = dd.querySelector(`td[title="${dateStr}"] .ant-picker-cell-inner`) || dd.querySelector(`td[title="${dateStr}"]`);
                            if (cell) {
                                cell.click();
                                return true;
                            }
                            return false;
                        }
                        """
                        picked = await frame.evaluate(js_pick_date, value.strip())
                        if not picked:
                            await loc.press("Enter")
                        await asyncio.sleep(0.3)
                    return True
            except Exception:
                continue
        return False

    async def _select_dropdown_by_label(
        self, frame: Frame, label_text: str, option_text: str, keep_open: bool = False
    ) -> bool:
        if not option_text:
            return True
        fallback_ids_map = {
            "语种": ["language"],
            "曲风": ["songTags"],
            "类型": ["type", "albumType", "subType", "category"],
        }
        try:
            if not keep_open:
                try:
                    await frame.page.keyboard.press("Escape")
                    await asyncio.sleep(0.15)
                except Exception:
                    pass

            tagged_sel = await self._find_select_selector_by_label(
                frame, label_text, fallback_ids_map.get(label_text, [])
            )
            if not tagged_sel:
                self.state.log(f"  [调试] 未找到「{label_text}」下拉框控件")
                return False

            trigger = frame.locator(tagged_sel).first
            await self._center_scroll(trigger)
            try:
                await trigger.click(timeout=3500)
            except Exception:
                await trigger.click(force=True, timeout=3500)
            await asyncio.sleep(0.55)

            # Find matching option ONLY inside visible (non-hidden) Ant Design Select OR TreeSelect dropdowns!
            # Note: NetEase's "语种" field is an Ant Design TreeSelect (.ant-select-tree) where "华语"
            # may be expanded by default with 20+ dialect children, pushing "纯音乐" below the scroll fold.
            js_collapse_tree_if_needed = """
            (targetText) => {
                const isVis = (el) => {
                    if (!el) return false;
                    const s = window.getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 10 && r.height > 10;
                };
                const dropdowns = Array.from(document.querySelectorAll('.ant-select-dropdown')).filter(
                    (d) => !d.classList.contains('ant-select-dropdown-hidden') && isVis(d)
                );
                if (!dropdowns.length) return false;
                const dd = dropdowns[dropdowns.length - 1];
                // Only collapse expanded parent nodes (like 华语) when target is NOT a Chinese dialect
                const chineseDialects = ['国语', '粤语', '闽南语', '客家话', '重庆话', '四川话', '天津话', '沪语', '吴语'];
                if (chineseDialects.includes(targetText)) return false;
                const openSwitchers = Array.from(dd.querySelectorAll('.ant-select-tree-switcher_open')).filter(isVis);
                if (openSwitchers.length) {
                    openSwitchers.forEach((sw) => sw.click());
                    return true;
                }
                return false;
            }
            """

            js_click_option = """
            (targetText) => {
                const isVis = (el) => {
                    if (!el) return false;
                    const s = window.getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 10 && r.height > 10;
                };
                const dropdowns = Array.from(document.querySelectorAll('.ant-select-dropdown')).filter(
                    (d) => !d.classList.contains('ant-select-dropdown-hidden') && isVis(d)
                );
                if (!dropdowns.length) {
                    return { ok: false, reason: 'no_visible_dropdown', avail: [] };
                }
                const dd = dropdowns[dropdowns.length - 1];
                const items = Array.from(
                    dd.querySelectorAll(
                        '.ant-select-tree-node-content-wrapper, .ant-select-item-option, .ant-select-dropdown-menu-item, li[role="option"], [role="option"]'
                    )
                ).filter(isVis);
                if (!items.length) {
                    return { ok: false, reason: 'empty_dropdown', text: (dd.innerText || '').trim().slice(0, 80), avail: [] };
                }
                let hit = items.find((el) => (el.innerText || '').trim() === targetText);
                if (!hit) {
                    hit = items.find((el) => (el.innerText || '').trim().startsWith(targetText));
                }
                if (!hit) {
                    hit = items.find((el) => (el.innerText || '').trim().includes(targetText));
                }
                if (hit) {
                    hit.scrollIntoView({ block: 'nearest' });
                    hit.click();
                    return { ok: true, matched: (hit.innerText || '').trim() };
                }
                // If virtualized list/tree didn't render target yet, scroll down one step and report scroll state
                const scroller = dd.querySelector('.ant-select-tree-list-holder, .rc-virtual-list-holder, .ant-select-dropdown-menu');
                if (scroller && scroller.scrollTop + scroller.clientHeight < scroller.scrollHeight - 4) {
                    scroller.scrollTop += Math.max(160, Math.floor(scroller.clientHeight * 0.75));
                    return { ok: false, reason: 'scrolled_more', avail: items.slice(0, 8).map((x) => (x.innerText || '').trim()) };
                }
                return { ok: false, reason: 'no_match', avail: items.slice(0, 12).map((x) => (x.innerText || '').trim()) };
            }
            """

            async def _try_select_in_frame(tgt_frame: Frame) -> dict:
                # Collapse expanded TreeSelect branches (e.g. 华语) first so sibling languages surface
                try:
                    if await tgt_frame.evaluate(js_collapse_tree_if_needed, option_text):
                        await asyncio.sleep(0.35)
                except Exception:
                    pass
                last_res = {"ok": False, "reason": "init"}
                for _ in range(10):
                    last_res = await tgt_frame.evaluate(js_click_option, option_text)
                    if isinstance(last_res, dict) and last_res.get("ok"):
                        return last_res
                    if isinstance(last_res, dict) and last_res.get("reason") == "scrolled_more":
                        await asyncio.sleep(0.2)
                        continue
                    break
                return last_res if isinstance(last_res, dict) else {"ok": False}

            res = await _try_select_in_frame(frame)
            if res.get("ok"):
                await asyncio.sleep(0.3)
                return True

            # If dropdown didn't open on first click, try mousedown + click on trigger
            if res.get("reason") == "no_visible_dropdown":
                await trigger.dispatch_event("mousedown")
                await trigger.click(force=True, timeout=3000)
                await asyncio.sleep(0.55)
                res = await _try_select_in_frame(frame)
                if res.get("ok"):
                    await asyncio.sleep(0.3)
                    return True

            if frame.page and frame.page.main_frame != frame:
                res2 = await _try_select_in_frame(frame.page.main_frame)
                if res2.get("ok"):
                    await asyncio.sleep(0.3)
                    return True

            self.state.log(f"  [调试] 下拉框「{label_text}」未匹配到「{option_text}」: {res}")
        except Exception as e:
            self.state.log(f"  [调试] 选择「{label_text}」异常: {e}")
        return False

    async def _fill_artist_field(self, frame: Frame, artists: List[ArtistBinding]) -> bool:
        if not artists:
            return True
        try:
            tagged_sel = await self._find_select_selector_by_label(
                frame, "专辑艺人", ["artistIds", "artistRepVos"]
            )
            if not tagged_sel:
                self.state.log("  [调试] 未找到专辑艺人控件")
                return False

            selector_box = frame.locator(tagged_sel).first
            any_ok = False

            for art in artists:
                keyword = str(art.ncm_id).strip() if (art.ncm_id and not art.unlinked) else (art.name or "").strip()
                if not keyword:
                    continue

                await self._center_scroll(selector_box)
                # Click the .ant-select-selector box (NOT the inner <input>, which is covered by placeholder!)
                try:
                    await selector_box.click(timeout=3500)
                except Exception:
                    await selector_box.click(force=True, timeout=3500)
                await asyncio.sleep(0.3)

                # Focus inner input and type via keyboard (works even when Ant Design marks input readonly until focused)
                inp = selector_box.locator("input").first
                if await inp.count() > 0:
                    try:
                        await inp.focus()
                    except Exception:
                        pass
                await frame.page.keyboard.press("Control+A")
                await frame.page.keyboard.press("Backspace")
                await frame.page.keyboard.type(keyword, delay=45)
                await asyncio.sleep(1.4)

                if art.ncm_id and not art.unlinked:
                    js_pick_artist = """
                    (targetName) => {
                        const isVis = (el) => {
                            if (!el) return false;
                            const s = window.getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 10 && r.height > 10;
                        };
                        const dropdowns = Array.from(document.querySelectorAll('.ant-select-dropdown')).filter(
                            (d) => !d.classList.contains('ant-select-dropdown-hidden') && isVis(d)
                        );
                        const dd = dropdowns[dropdowns.length - 1];
                        if (!dd) return { ok: false, reason: 'no_dropdown' };
                        // 1. Standard Ant Design options
                        const options = Array.from(
                            dd.querySelectorAll('.ant-select-item-option, .ant-select-dropdown-menu-item, [role="option"]')
                        ).filter(isVis);
                        if (options.length) {
                            const lower = (targetName || '').toLowerCase();
                            const hit = options.find((o) => (o.innerText || '').toLowerCase().includes(lower)) || options[0];
                            hit.click();
                            return { ok: true, matched: (hit.innerText || '').trim().slice(0, 40) };
                        }
                        // 2. NetEase custom avatar-card grid inside artist dropdown
                        const imgs = Array.from(dd.querySelectorAll('img')).filter(isVis);
                        if (imgs.length) {
                            const lower = (targetName || '').toLowerCase();
                            const tiles = imgs.map((img) => img.closest('li, [class*="item"], [class*="card"], div') || img);
                            const hit = tiles.find((t) => (t.innerText || '').toLowerCase().includes(lower)) || tiles[0];
                            hit.click();
                            return { ok: true, matched: (hit.innerText || 'avatar_tile').trim().slice(0, 40) };
                        }
                        return { ok: false, reason: 'no_option', text: (dd.innerText || '').trim().slice(0, 80) };
                    }
                    """
                    res = await frame.evaluate(js_pick_artist, art.ncm_name or art.name)
                    if isinstance(res, dict) and res.get("ok"):
                        any_ok = True
                        await asyncio.sleep(0.45)
                        continue
                    else:
                        self.state.log(f"  [调试] 专辑艺人「{keyword}」下拉未选中: {res}")
                else:
                    js_direct_add = """
                    () => {
                        const isVis = (el) => {
                            if (!el) return false;
                            const s = window.getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 10 && r.height > 10;
                        };
                        const el = Array.from(document.querySelectorAll('a, button, span, div')).find(
                            (x) => isVis(x) && x.children.length === 0 && (x.innerText || '').includes('点击直接添加')
                        );
                        if (el) { el.click(); return true; }
                        return false;
                    }
                    """
                    clicked = await frame.evaluate(js_direct_add)
                    if clicked:
                        any_ok = True
                        await asyncio.sleep(0.45)
                        continue

                await frame.page.keyboard.press("Enter")
                any_ok = True
                await asyncio.sleep(0.4)

            try:
                await frame.page.keyboard.press("Escape")
                await asyncio.sleep(0.2)
            except Exception:
                pass
            return any_ok
        except Exception as e:
            self.state.log(f"  [调试] 填写专辑艺人异常: {e}")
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
        # On a fresh NetEase add-album page, there are 0 discs initially!
        # Click "添加光盘" until we have at least `disc_idx` discs (including Disc 01!).
        batch_btns = frame.get_by_text("批量上传歌曲")
        add_disc_btn = frame.get_by_text("添加光盘").first

        for _ in range(disc_idx + 2):
            cur_count = await batch_btns.count()
            if cur_count >= disc_idx:
                break
            if await add_disc_btn.count() == 0:
                self.state.log("  [提示] 未找到「添加光盘」按钮，跳过本碟音频自动上传")
                return
            await add_disc_btn.scroll_into_view_if_needed()
            await add_disc_btn.click(timeout=5000)
            self.state.log(f"  已点击「添加光盘」创建 Disc {cur_count + 1:02d}")
            await asyncio.sleep(0.9)

        btn_count = await batch_btns.count()
        if btn_count < disc_idx:
            self.state.log(f"  [提示] 点击「添加光盘」后仍未找到 Disc {disc_idx:02d} 的「批量上传歌曲」按钮")
            return

        target_btn = batch_btns.nth(disc_idx - 1)
        await target_btn.scroll_into_view_if_needed()

        # Also check if the disc block has a direct <input type="file"> (even cleaner, no file chooser needed)
        disc_blocks = frame.locator("#songs [class*='disc___']")
        direct_audio_input = None
        if await disc_blocks.count() >= disc_idx:
            cand_inp = disc_blocks.nth(disc_idx - 1).locator("input[type='file']").first
            if await cand_inp.count() > 0:
                direct_audio_input = cand_inp

        # Upload sequentially one-by-one to guarantee strict track ordering
        uploaded_tracks: List[TrackMeta] = []
        for t in tracks:
            if not t.file_path or not Path(t.file_path).exists():
                self.state.log(f"  [跳过] Disc {disc_idx:02d} #{t.track_number} {t.title}（无本地音频文件）")
                continue
            try:
                if direct_audio_input is not None:
                    await direct_audio_input.set_input_files(t.file_path)
                else:
                    async with frame.page.expect_file_chooser(timeout=8000) as fc_info:
                        await target_btn.click(timeout=5000)
                    fc = await fc_info.value
                    await fc.set_files(t.file_path)
                uploaded_tracks.append(t)
                self.state.log(f"  已注入音频: Disc {disc_idx:02d} #{t.track_number:02d} {t.title}")
                await asyncio.sleep(1.2)
            except Exception as e:
                self.state.log(f"  [提示] 上传 {t.title} 时需手动确认: {e}")

        if uploaded_tracks:
            await self._rename_uploaded_disc_tracks(frame, disc_idx, uploaded_tracks)

    async def _rename_uploaded_disc_tracks(
        self, frame: Frame, disc_idx: int, tracks: List[TrackMeta]
    ) -> None:
        """Click '编辑' on each uploaded row in Disc `disc_idx` and replace raw filename with clean track.title."""
        await asyncio.sleep(1.5)
        tables = frame.locator("#songs .ant-table-wrapper")
        if await tables.count() < disc_idx:
            tables = frame.locator(".ant-table-wrapper")
        if await tables.count() < disc_idx:
            self.state.log(f"  [改名调试] 未找到 Disc {disc_idx:02d} 歌曲表格")
            return

        table = tables.nth(disc_idx - 1)
        rows = table.locator("tbody tr:not(.ant-table-measure-row):not(.ant-table-placeholder)")
        row_count = await rows.count()
        if row_count == 0:
            self.state.log(f"  [改名调试] Disc {disc_idx:02d} 表格暂无歌曲行")
            return

        self.state.log(f"  开始批量修正 Disc {disc_idx:02d} 歌曲名（共 {min(row_count, len(tracks))} 首）...")
        renamed = 0
        for i, t in enumerate(tracks):
            if i >= row_count or not (t.title or "").strip():
                continue
            target_title = t.title.strip()
            row = rows.nth(i)
            try:
                await self._center_scroll(row)
                edit_btn = row.locator("a, span, button").filter(has_text=re.compile(r"^\s*编辑\s*$")).first
                if await edit_btn.count() == 0:
                    continue
                try:
                    await edit_btn.click(timeout=3000)
                except Exception:
                    await edit_btn.click(force=True, timeout=3000)
                await asyncio.sleep(0.45)

                # Case A: An edit modal popped up
                modal = frame.locator(".ant-modal:visible, [role='dialog']:visible").last
                if await modal.count() > 0 and await modal.is_visible():
                    js_fill_modal_title = """
                    (newTitle) => {
                        const isVis = (el) => {
                            if (!el) return false;
                            const s = window.getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 10 && r.height > 10;
                        };
                        const modals = Array.from(document.querySelectorAll('.ant-modal, [role="dialog"]')).filter(isVis);
                        const m = modals[modals.length - 1];
                        if (!m) return { ok: false, reason: 'no_modal' };
                        let inp = null;
                        const lbl = Array.from(m.querySelectorAll('label')).find((l) => (l.innerText || '').includes('歌曲名'));
                        if (lbl && lbl.getAttribute('for')) {
                            inp = document.getElementById(lbl.getAttribute('for'));
                        }
                        if (!inp && lbl) {
                            const fi = lbl.closest('.ant-form-item, .ant-row');
                            if (fi) inp = fi.querySelector('input[type="text"], input:not([type])');
                        }
                        if (!inp) {
                            inp = Array.from(m.querySelectorAll('input')).find(
                                (x) => isVis(x) && (!x.type || x.type === 'text')
                            );
                        }
                        if (!inp) return { ok: false, reason: 'no_input' };
                        inp.setAttribute('data-ncm-track-title-inp', '1');
                        return { ok: true };
                    }
                    """
                    res = await frame.evaluate(js_fill_modal_title, target_title)
                    if isinstance(res, dict) and res.get("ok"):
                        m_inp = frame.locator("[data-ncm-track-title-inp='1']").first
                        await m_inp.click(timeout=2000)
                        await m_inp.fill(target_title, timeout=2500)
                        await frame.evaluate("() => document.querySelectorAll('[data-ncm-track-title-inp]').forEach(e => e.removeAttribute('data-ncm-track-title-inp'))")
                        save_btn = modal.locator(".ant-modal-footer .ant-btn-primary, .ant-btn-primary").first
                        if await save_btn.count() == 0:
                            save_btn = modal.locator("button").filter(has_text=re.compile(r"^\s*(确\s*定|保\s*存)\s*$")).last
                        if await save_btn.count() > 0:
                            await save_btn.click(timeout=3000)
                            await asyncio.sleep(0.45)
                            renamed += 1
                            continue
                    # Close unexpected modal cleanly
                    try:
                        await frame.page.keyboard.press("Escape")
                    except Exception:
                        pass
                    continue

                # Case B: Inline input appeared inside the table row itself
                inline_inp = row.locator("input[type='text'], input:not([type])").first
                if await inline_inp.count() > 0 and await inline_inp.is_visible():
                    await inline_inp.click(timeout=2500)
                    await inline_inp.fill(target_title, timeout=2500)
                    save_inline = row.locator("a, span, button").filter(
                        has_text=re.compile(r"^\s*(保\s*存|确\s*定|完\s*成)\s*$")
                    ).first
                    if await save_inline.count() > 0:
                        await save_inline.click(timeout=2500)
                    else:
                        await inline_inp.press("Enter")
                    await asyncio.sleep(0.35)
                    renamed += 1
                    continue

                if i == 0:
                    self.state.log("  [改名调试] 点击「编辑」后未检测到弹窗或行内输入框")
            except Exception as e:
                if i == 0:
                    self.state.log(f"  [改名调试] 修正第 1 首歌曲名异常: {e}")

        self.state.log(f"  Disc {disc_idx:02d} 歌曲名修正完成：{renamed}/{min(row_count, len(tracks))} 首")

    async def _check_agreement_checkbox(self, frame: Frame) -> bool:
        """Check '同意《网易云音乐内容发布需知》' checkbox without clicking 提交审核."""
        try:
            js_find_and_check = """
            () => {
                const candidates = Array.from(document.querySelectorAll('label.ant-checkbox-wrapper, .ant-checkbox-wrapper'));
                let target = candidates.find((el) => (el.innerText || '').includes('内容发布需知') || (el.innerText || '').includes('同意'));
                if (!target) {
                    const cb = Array.from(document.querySelectorAll('input[type="checkbox"]')).pop();
                    if (cb) target = cb.closest('label') || cb;
                }
                if (!target) return { ok: false, reason: 'not_found' };
                const inp = target.tagName === 'INPUT' ? target : target.querySelector('input[type="checkbox"]');
                if (inp && inp.checked) return { ok: true, already: true };
                target.setAttribute('data-ncm-agree-target', '1');
                return { ok: true, already: false };
            }
            """
            res = await frame.evaluate(js_find_and_check)
            if not isinstance(res, dict) or not res.get("ok"):
                return False
            if res.get("already"):
                return True
            loc = frame.locator("[data-ncm-agree-target='1']").first
            await self._center_scroll(loc)
            cb_inp = loc.locator("input[type='checkbox']").first
            if await cb_inp.count() > 0:
                await cb_inp.check(force=True, timeout=3000)
            else:
                await loc.click(force=True, timeout=3000)
            await frame.evaluate("() => document.querySelectorAll('[data-ncm-agree-target]').forEach(e => e.removeAttribute('data-ncm-agree-target'))")
            await asyncio.sleep(0.25)
            return True
        except Exception as e:
            self.state.log(f"  [调试] 勾选协议复选框异常: {e}")
            return False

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

                # 3. Tracks by disc (isolated try/except so Step 4 sources ALWAYS run)
                if payload.tracks:
                    try:
                        discs: Dict[int, List[TrackMeta]] = defaultdict(list)
                        for t in sorted(payload.tracks, key=lambda x: (x.disc, x.track_number)):
                            discs[t.disc].append(t)
                        total_discs = len(discs)
                        for idx, disc_num in enumerate(sorted(discs.keys()), start=1):
                            self.state.log(f"正在处理 Disc {disc_num:02d}（共 {len(discs[disc_num])} 首）...", 70 + int(20 * idx / max(1, total_discs)))
                            await self._upload_disc_tracks(frame, disc_num, discs[disc_num])
                    except Exception as e:
                        self.state.log(f"歌曲列表上传环节遇到提示（将继续填资料来源）: {e}")

                # 4. Sources & remark
                if payload.sources:
                    src_text = "\n".join(s.strip() for s in payload.sources if s.strip())
                    ok_src = await self._fill_text_by_label(frame, "资料来源", src_text)
                    self.state.log(f"资料来源已填入 ({'OK' if ok_src else '需人工核对'})", 95)

                if payload.remark:
                    await self._fill_text_by_label(frame, "补充备注", payload.remark)

                # 5. Auto-check the agreement checkbox ("同意《网易云音乐内容发布需知》"), NEVER click 提交审核
                ok_agree = await self._check_agreement_checkbox(frame)
                self.state.log(f"勾选内容发布需知协议 ({'OK' if ok_agree else '请手动勾选'})", 98)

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
