"""Issue #273: 実ブラウザー（Playwright）による生徒多言語初期画面・入力正規化・a11y・テーマ・先生警告板 E2E 検証。"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import contextmanager

import pytest
import uvicorn

from server.asr.fake_engine import FakeASREngine
from server.main import create_app
from server.mt.fake_engine import FakeTranslationEngine
from server.publication import Publication
from server.turn.assembler import Turn
from tests.certificates import write_pair
from tests.helpers import JOIN_CODE, TEACHER_CODE, make_ws_test_config


def _launch_browser(playwright):
    for options in ({"channel": "msedge"}, {}):
        try:
            return playwright.chromium.launch(headless=True, **options)
        except Exception:
            continue
    pytest.skip("headless Edge/Chromium browser is not installed")


@contextmanager
def live_server(tmp_path):
    config = make_ws_test_config()
    config.server.cert_dir = str(tmp_path)
    write_pair(tmp_path, ip="192.168.5.25", days=10, starts=-1)
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}
    ready = threading.Event()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="on")
    )

    def _serve() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder["loop"] = loop

        async def _run() -> None:
            orig_startup = server.startup

            async def _startup(sockets=None):
                await orig_startup(sockets=sockets)
                ready.set()

            server.startup = _startup  # type: ignore[method-assign]
            await server.serve()

        try:
            loop.run_until_complete(_run())
        finally:
            loop.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    assert ready.wait(10.0), "live server failed to start"
    port = server.servers[0].sockets[0].getsockname()[1]
    loop = loop_holder["loop"]

    def call(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=15.0)

    try:
        yield f"http://127.0.0.1:{port}", app, call
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


_CONTRAST_JS = r"""
(selectors) => {
  function parseRgb(str) {
    const m = String(str).match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([0-9.]+))?\)/);
    if (!m) return null;
    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
  }
  function effectiveBg(el) {
    let cur = el;
    while (cur) {
      const rgb = parseRgb(getComputedStyle(cur).backgroundColor);
      if (rgb && rgb[3] > 0.01) return rgb;
      cur = cur.parentElement;
    }
    return [255, 255, 255, 1];
  }
  function lum([r, g, b]) {
    const f = (v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  }
  const results = {};
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    if (!el) {
      results[sel] = null;
      continue;
    }
    const fg = parseRgb(getComputedStyle(el).color);
    const bg = effectiveBg(el);
    const l1 = lum(fg), l2 = lum(bg);
    results[sel] = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  }
  return results;
}
"""


@pytest.mark.timeout(60)
def test_connection_help_steps_remain_legible_in_both_color_schemes(tmp_path):
    playwright_mod = pytest.importorskip("playwright.sync_api")
    with live_server(tmp_path) as (base_url, _, _), playwright_mod.sync_playwright() as pw:
        browser = _launch_browser(pw)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            for scheme in ("light", "dark"):
                page.emulate_media(color_scheme=scheme)
                page.goto(base_url + "/connection-help")
                selectors = ["h1", "nav a"]
                for lang in ("ja", "en", "zh"):
                    section = f"section[lang={lang}]"
                    selectors.append(f"{section} h2")
                    steps = page.locator(f"{section} li").count()
                    assert steps > 0
                    selectors.extend(f"{section} li:nth-of-type({i + 1})" for i in range(steps))
                for selector, ratio in page.evaluate(_CONTRAST_JS, selectors).items():
                    assert ratio is not None and ratio >= 4.5, (scheme, selector, ratio)
        finally:
            browser.close()


@pytest.mark.timeout(90)
def test_issue_273_browser_student_and_teacher_e2e(tmp_path):
    playwright_mod = pytest.importorskip("playwright.sync_api")

    with live_server(tmp_path) as (base_url, app, call):
        lesson = app.state.lesson
        pipeline = app.state.pipeline

        with playwright_mod.sync_playwright() as pw:
            browser = _launch_browser(pw)
            try:
                errors: list[str] = []

                # --- 1. Multilingual initial join screen + ?code= stripping ---
                context = browser.new_context(viewport={"width": 420, "height": 780})
                page = context.new_page()
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.goto(f"{base_url}/?code={JOIN_CODE}&keep=1")
                page.locator('#lang-options button[data-code="en"]').wait_for(state="visible", timeout=5000)

                # ?code= stripped while preserving other params
                assert page.evaluate("() => location.search") == "?keep=1"
                assert page.locator("#code-input").input_value() == JOIN_CODE

                # Trilingual initial text before language selection
                join_text = page.locator("#join-screen").inner_text()
                assert "参加コード" in join_text and "Join code" in join_text and "参加码" in join_text
                assert "Connection help" in join_text and "连接帮助" in join_text

                # --- 2. Full-width digit normalization & Enter key form submit ---
                page.locator("#code-input").fill("４８３１")
                assert page.locator("#code-input").input_value() == "4831"
                assert page.locator(".code-cells span").all_inner_texts() == ["4", "8", "3", "1"]

                # Select English -> translates join UI and persists lb_lang
                page.locator('#lang-options button[data-code="en"]').click()
                assert page.evaluate("() => localStorage.getItem('lb_lang')") == "en"
                assert "Join" in page.locator("#join-btn").inner_text()

                # Reload preserves saved language
                page.reload()
                page.locator('#lang-options button[data-code="en"].selected').wait_for(state="visible", timeout=5000)
                assert page.evaluate("() => document.documentElement.lang") == "en"

                # Submit with Enter key (no page reload)
                call(lesson.control("start"))
                page.locator("#code-input").fill("４８３１")
                page.locator("#code-input").press("Enter")
                page.locator("#caption-screen").wait_for(state="visible", timeout=5000)

                # --- 3. Deliver 2 captions, check lang="ja" on .ja and WCAG AA >= 4.5 in light & dark ---
                async def emit_two() -> None:
                    for text in ("最初の字幕です。", "最新の字幕です。"):
                        turn = Turn(text, 0.0, 1.0, 5, time.monotonic(), 1, "strong_end")
                        utt = pipeline.captions.confirm(turn)
                        await pipeline.captions.publish(utt, closed_at=turn.closed_at)
                    await pipeline.captions.drain(timeout=10.0)

                call(emit_two())
                page.locator('#cards .card[data-seq="2"]').wait_for(state="visible", timeout=5000)
                assert page.locator('#cards .card[data-seq="1"] .ja').get_attribute("lang") == "ja"
                assert page.locator('#cards .card[data-seq="2"] .ja').get_attribute("lang") == "ja"

                contrast_selectors = [
                    '#cards .card[data-seq="1"] .text',
                    '#cards .card[data-seq="1"] .ja',
                    '#cards .card[data-seq="1"] .time',
                    '#cards .card[data-seq="2"].latest .text',
                    '#cards .card[data-seq="2"].latest .ja',
                    '#cards .card[data-seq="2"].latest .time',
                    "#settings-btn",
                ]

                # Explicit Light mode contrast check
                page.locator("#settings-btn").click()
                page.locator("#settings-sheet").wait_for(state="visible", timeout=3000)
                assert page.locator("#settings-btn").get_attribute("aria-expanded") == "true"

                # --- 4. Keyboard focus trap inside #settings-sheet ---
                # Shift+Tab from first focusable wraps to last focusable inside sheet
                page.keyboard.press("Shift+Tab")
                assert page.evaluate("() => document.activeElement?.id") == "lang-select"
                # Tab from last focusable wraps back to first focusable inside sheet
                page.keyboard.press("Tab")
                assert page.evaluate("() => document.activeElement?.id") == "settings-close"

                # Switch theme to light and verify contrast >= 4.5
                page.locator('#theme-buttons button[data-theme-value="light"]').click()
                assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
                page.keyboard.press("Escape")
                page.locator("#settings-sheet").wait_for(state="hidden", timeout=3000)
                assert page.locator("#settings-btn").get_attribute("aria-expanded") == "false"
                assert page.evaluate("() => document.activeElement?.id") == "settings-btn"

                light_ratios = page.evaluate(_CONTRAST_JS, contrast_selectors)
                for sel, ratio in light_ratios.items():
                    assert ratio is not None and ratio >= 4.5, f"Light contrast failed for {sel}: {ratio}"

                # Switch theme to dark and verify contrast >= 4.5 + persistence across reload
                page.locator("#settings-btn").click()
                page.locator('#theme-buttons button[data-theme-value="dark"]').click()
                assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"
                assert page.evaluate("() => localStorage.getItem('lb_theme')") == "dark"
                page.keyboard.press("Escape")

                dark_ratios = page.evaluate(_CONTRAST_JS, contrast_selectors)
                for sel, ratio in dark_ratios.items():
                    assert ratio is not None and ratio >= 4.5, f"Dark contrast failed for {sel}: {ratio}"

                page.reload()
                page.locator("#join-screen").wait_for(state="visible", timeout=5000)
                assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

                # Verify prefers-reduced-motion actually disables #tail-progress::before animation
                page.emulate_media(reduced_motion="reduce")
                page.locator("#code-input").fill(JOIN_CODE)
                page.locator("#code-input").press("Enter")
                page.locator("#caption-screen").wait_for(state="visible", timeout=5000)
                page.evaluate("""() => {
                    const p = document.createElement('div');
                    p.id = 'tail-progress';
                    document.getElementById('cards').appendChild(p);
                }""")
                anim_name = page.evaluate(
                    "() => getComputedStyle(document.getElementById('tail-progress'), '::before').animationName"
                )
                assert anim_name == "none", f"Expected reduced-motion animationName=='none', got {anim_name!r}"
                context.close()

                # --- 5. Remote teacher page: cert warning plate (role=alert) + auth-gated join info ---
                t_page = browser.new_page(viewport={"width": 1280, "height": 800})
                t_page.on("pageerror", lambda err: errors.append(str(err)))
                # Simulate remote LAN Chromebook /api/teacher-info (no code, no join_url, no teacher_code)
                t_page.route(
                    "**/api/teacher-info",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=(
                            '{"teacher_url":"https://192.168.5.25:8443/teacher","tls":{},'
                            '"languages":[{"code":"en","label":"English"}],'
                            '"cert_warning":"証明書の有効期限が近づいています（残り10日）。"}'
                        ),
                    ),
                )
                t_page.goto(f"{base_url}/teacher")
                t_page.locator("#cert-warning").wait_for(state="visible", timeout=5000)
                assert t_page.locator("#cert-warning").get_attribute("role") == "alert"
                assert "残り10日" in t_page.locator("#cert-warning").inner_text()
                t_page.locator("#teacher-join-form").wait_for(state="visible", timeout=5000)
                assert t_page.locator("#join-code").inner_text().strip() == "----"

                # Authenticate with teacher_code -> receives join_code & join_url via WS Joined
                t_page.locator("#teacher-code").fill(TEACHER_CODE)
                t_page.locator("#teacher-join-btn").click()
                t_page.locator("#teacher-join-form").wait_for(state="hidden", timeout=5000)
                assert t_page.locator("#join-code").inner_text().strip() == JOIN_CODE
                assert f"/?code={JOIN_CODE}" in t_page.locator("#join-url").inner_text()
                t_page.close()

                assert errors == [], f"Unexpected browser pageerror(s): {errors}"
            finally:
                browser.close()
