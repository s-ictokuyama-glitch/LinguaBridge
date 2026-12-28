"""Issue #272: 実ブラウザー（Playwright + ライブ FastAPI サーバー）による先生画面 UX 検証。"""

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
from tests.helpers import JOIN_CODE, TEACHER_CODE, make_ws_test_config


def _launch_browser(playwright):
    for options in ({"channel": "msedge"}, {}):
        try:
            return playwright.chromium.launch(headless=True, **options)
        except Exception:
            continue
    pytest.skip("headless Edge/Chromium browser is not installed")


@contextmanager
def live_teacher_server():
    config = make_ws_test_config()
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
    server_config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="error", lifespan="on",
    )
    server = uvicorn.Server(server_config)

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
    try:
        yield f"http://127.0.0.1:{port}", app, loop
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


def _run_on_loop(loop: asyncio.AbstractEventLoop, coro):
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=10.0)


def test_lost_close_code_still_releases_the_old_microphone_after_handover():
    playwright_sync = pytest.importorskip("playwright.sync_api")
    with live_teacher_server() as (base_url, _, _), playwright_sync.sync_playwright() as pw:
        browser = _launch_browser(pw)
        try:
            first = browser.new_page()
            first.add_init_script("""
                window.replies = [];
                navigator.mediaDevices.getUserMedia = async () => {
                    window.audio = new AudioContext();
                    window.mic = audio.createMediaStreamDestination().stream;
                    return mic;
                };
                window.WebSocket = class extends WebSocket {
                    constructor(...args) {
                        super(...args);
                        super.addEventListener("message", e => {
                            const {type} = JSON.parse(e.data);
                            if (type === "joined" || type === "join_rejected") replies.push(type);
                        });
                    }
                    addEventListener(event, callback, options) {
                        if (event !== "close") return super.addEventListener(event, callback, options);
                        // Wi-Fiが途切れて旧ページには交代通知が届かない。
                        return super.addEventListener(event, e => callback(e.code === 4000
                            ? new CloseEvent("close", {code: 1006}) : e), options);
                    }
                };
            """)
            first.goto(f"{base_url}/teacher")
            first.locator("#start-btn").click(timeout=5000)
            first.wait_for_function("state.sessionState === 'live'", timeout=5000)
            current = browser.new_page()
            current.goto(f"{base_url}/teacher")
            current.wait_for_function("state.joined && state.sessionState === 'live'", timeout=5000)
            first.wait_for_function("replies.length > 1", timeout=7000)
            assert first.evaluate("replies") == ["joined", "join_rejected"]
            first.wait_for_function("mic.getAudioTracks()[0].readyState === 'ended'", timeout=3000)
            assert "別のタブ・端末" in first.locator("#page-error").inner_text()
            assert current.evaluate("state.joined")
            current.locator("#pause-btn").click(timeout=5000)
            current.wait_for_function("state.sessionState === 'paused'", timeout=5000)
        finally:
            browser.close()


def test_teacher_browser_end_confirm_preview_alerts_scroll_meter_tablet_and_safari15() -> None:
    playwright_sync = pytest.importorskip("playwright.sync_api")

    with live_teacher_server() as (base_url, app, loop):
        with playwright_sync.sync_playwright() as pw:
            browser = _launch_browser(pw)
            try:
                # 1. タブレット幅 (768x1024) + Safari 15 相当 (AbortSignal.timeout 無し) で先生画面を開く
                context = browser.new_context(viewport={"width": 768, "height": 1024})
                page = context.new_page()
                page_errors: list[str] = []
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                page.add_init_script("if (typeof AbortSignal !== 'undefined') delete AbortSignal.timeout;")
                page.goto(f"{base_url}/teacher", wait_until="domcontentloaded")

                # 先生 WS 接続と参加コード表示を待つ
                page.wait_for_function("() => document.getElementById('join-code').textContent === '4831'")
                page.wait_for_function("() => !document.getElementById('start-btn').disabled")

                # タブレット幅で操作ボタンが見切れないこと・横はみ出しがないこと
                layout = page.evaluate("""() => {
                    const vw = window.innerWidth;
                    const ids = ['start-btn', 'pause-btn', 'end-btn'];
                    const rects = ids.map(id => {
                        const r = document.getElementById(id).getBoundingClientRect();
                        return { id, left: r.left, right: r.right, width: r.width };
                    });
                    return { vw, scrollWidth: document.documentElement.scrollWidth, rects };
                }""")
                assert layout["scrollWidth"] <= layout["vw"] + 1
                for r in layout["rects"]:
                    assert r["width"] > 0
                    assert 0 <= r["left"] and r["right"] <= layout["vw"] + 1

                # 警告板 3 種が role="alert" で独立していること
                roles = page.evaluate("""() => ({
                    rec: document.getElementById('recording-warning').getAttribute('role'),
                    inf: document.getElementById('inference-warning').getAttribute('role'),
                    mic: document.getElementById('mic-notice').getAttribute('role'),
                })""")
                assert roles == {"rec": "alert", "inf": "alert", "mic": "alert"}

                # 翻訳プレビューは既定で閉じていること
                assert page.evaluate("() => document.getElementById('translation-preview').open") is False

                # 生徒 2 言語（en/zh）を接続し、授業を live にする
                student_en = context.new_page()
                student_en.goto(f"{base_url}/?code={JOIN_CODE}", wait_until="domcontentloaded")
                student_en.click("#lang-options button[data-code='en']")
                student_en.click("#join-btn")
                student_en.wait_for_selector("#caption-screen:not([hidden])")

                student_zh = context.new_page()
                student_zh.goto(f"{base_url}/?code={JOIN_CODE}", wait_until="domcontentloaded")
                student_zh.click("#lang-options button[data-code='zh']")
                student_zh.click("#join-btn")
                student_zh.wait_for_selector("#caption-screen:not([hidden])")

                async def start_and_publish():
                    lesson = app.state.lesson
                    teacher = lesson.roster.teacher()
                    assert teacher is not None
                    await lesson.control("start")
                    for i in range(1, 21):
                        turn = Turn(f"発話テスト {i} です。", 0.0, 1.0, 10, time.monotonic(), 1, "strong_end")
                        await app.state.pipeline._publish_turn(turn, closed_at=turn.closed_at)
                    await app.state.pipeline.captions.drain(timeout=5)
                    # Stats を即時 1 回配信して activeLangs を同期
                    app.state.lesson.roster.send_teacher({
                        "type": "stats",
                        "students": 2,
                        "langs": {"en": 1, "zh": 1},
                        "queue_depth": 0,
                        "median_delay_ms": 10,
                    })

                _run_on_loop(loop, start_and_publish())

                page.wait_for_function("() => document.querySelectorAll('#transcript li').length >= 20")

                # 翻訳プレビューを開くと en / zh の直近 2 件が見えること
                page.click("#translation-preview > summary")
                assert page.evaluate("() => document.getElementById('translation-preview').open") is True
                page.wait_for_function(
                    "() => document.querySelectorAll('#translation-preview-list .preview-lang').length === 2"
                )
                preview_data = page.evaluate("""() => {
                    const out = {};
                    for (const box of document.querySelectorAll('#translation-preview-list .preview-lang')) {
                        out[box.dataset.lang] = [...box.querySelectorAll('.preview-item')].map(n => n.textContent);
                    }
                    return out;
                }""")
                assert len(preview_data["en"]) == 2
                assert "#19" in preview_data["en"][0] and "#20" in preview_data["en"][1]
                assert len(preview_data["zh"]) == 2
                assert "#19" in preview_data["zh"][0] and "#20" in preview_data["zh"][1]

                # 文字起こしを上スクロールすると、新着 asr_final で最下部へ引き戻されないこと
                page.evaluate("""() => {
                    const ul = document.getElementById('transcript');
                    ul.scrollTop = 0;
                    ul.dispatchEvent(new Event('scroll'));
                }""")

                async def publish_one_more():
                    turn = Turn("追加の発話 21 です。", 0.0, 1.0, 10, time.monotonic(), 1, "strong_end")
                    await app.state.pipeline._publish_turn(turn, closed_at=turn.closed_at)
                    await app.state.pipeline.captions.drain(timeout=5)

                _run_on_loop(loop, publish_one_more())
                page.wait_for_function("() => document.querySelectorAll('#transcript li').length >= 21")
                assert page.evaluate("() => document.getElementById('transcript').scrollTop") == 0

                # 録画保存エラー警告板が #mic-status 更新で上書きされないこと
                async def send_warnings():
                    roster = app.state.lesson.roster
                    roster.send_teacher({"type": "error", "code": "recording_save_failed", "message": "保存失敗テスト"})
                    roster.send_teacher({"type": "error", "code": "recording_pending", "message": "待機中テスト"})

                _run_on_loop(loop, send_warnings())
                page.wait_for_function("() => !document.getElementById('recording-warning').hidden")
                assert "保存失敗テスト" in page.text_content("#recording-warning")
                assert "待機中テスト" in page.text_content("#mic-status")

                # マイクメーターバーが transform: scaleX(...) で更新されること
                page.evaluate("() => { const a = new Int16Array(160); a.fill(1500); updateMicMeter(a.buffer); }")
                meter_transform = page.evaluate("() => document.getElementById('mic-meter-bar').style.transform")
                assert meter_transform.startswith("scaleX(")

                # 終了ボタン 1 クリックでは終了せず確認 UI が出て、確定クリックで終了すること
                page.click("#end-btn")
                assert page.evaluate("() => !document.getElementById('end-confirm-group').hidden") is True
                assert app.state.lesson.state == "live"

                page.click("#end-cancel-btn")
                assert page.evaluate("() => document.getElementById('end-confirm-group').hidden") is True
                assert app.state.lesson.state == "live"

                page.click("#end-btn")
                page.click("#end-confirm-btn")
                page.wait_for_function("() => document.body.dataset.state === 'ended'")
                assert app.state.lesson.state == "ended"
                assert page_errors == []
            finally:
                browser.close()
