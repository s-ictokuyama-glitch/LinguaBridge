"""Issue #271: 実ブラウザー（Playwright + ライブ FastAPI サーバー）による生徒画面 UX 検証。"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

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
def live_student_server():
    config = make_ws_test_config()
    config.history_resend = 200
    config.limits.send_queue_max = 512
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

    def call(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=15.0)

    try:
        yield f"http://127.0.0.1:{port}", app, call
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


@pytest.mark.timeout(90)
def test_issue_271_student_browser_end_to_end():
    playwright_mod = pytest.importorskip("playwright.sync_api")

    with live_student_server() as (base_url, app, call):
        lesson = app.state.lesson
        pipeline = app.state.pipeline

        with playwright_mod.sync_playwright() as pw:
            browser = _launch_browser(pw)
            try:
                errors: list[str] = []

                # 1. 初回接続失敗のエラー明示: joined を返さずに WS 切断させて参加を押す
                fail_page = browser.new_page(viewport={"width": 420, "height": 760})
                fail_page.on("pageerror", lambda err: errors.append(str(err)))
                fail_page.route_web_socket(
                    "**/ws",
                    lambda ws: ws.on_message(lambda _msg: ws.close(code=1011)),
                )
                fail_page.goto(f"{base_url}/?code={JOIN_CODE}")
                fail_page.locator('#lang-options button[data-code="en"]').click()
                fail_page.locator("#join-btn").click()
                fail_page.locator("#join-error").wait_for(state="visible", timeout=5000)
                assert "Could not connect" in fail_page.locator("#join-error").inner_text()
                fail_page.close()

                # 2. 正常参加してライブ開始
                page = browser.new_page(viewport={"width": 420, "height": 760})
                page.on("pageerror", lambda err: errors.append(str(err)))
                call(lesson.control("start"))
                page.goto(f"{base_url}/?code={JOIN_CODE}")
                page.locator('#lang-options button[data-code="en"]').click()
                page.locator("#join-btn").click()
                page.locator("#caption-screen").wait_for(state="visible", timeout=5000)

                # 3. 字幕末尾の進行表示: speaking -> translating -> 新着字幕で消去
                call(pipeline._broadcast_speaking(pipeline._speaking_signal.on_vad_activity()))
                tail = page.locator("#tail-progress")
                tail.wait_for(state="visible", timeout=5000)
                assert tail.get_attribute("data-stage") == "speaking"

                call(pipeline._broadcast_speaking(pipeline._speaking_signal.on_asr_settled(False, False, False)))
                page.wait_for_function(
                    'document.querySelector("#tail-progress")?.dataset.stage === "translating"',
                    timeout=5000,
                )

                # 1件目の発話（固定の過去時刻を付与してサーバー時刻表示も同時検証）
                fixed_time = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=9)))

                async def emit_utterances(start_idx: int, count: int, *, fixed_dt: datetime | None = None):
                    for i in range(start_idx, start_idx + count):
                        turn = Turn(
                            f"授業の長い説明文その{i}で折り返しを確認します。",
                            0.0, 1.0, 5, time.monotonic(), 1, "strong_end",
                        )
                        utt = pipeline.captions.confirm(turn)
                        if fixed_dt is not None:
                            utt.created_at = fixed_dt
                        await pipeline.captions.publish(utt, closed_at=turn.closed_at)
                    await pipeline.captions.drain(timeout=10.0)

                call(emit_utterances(1, 1, fixed_dt=fixed_time))
                page.locator('#cards .card[data-seq="1"]').wait_for(state="visible", timeout=5000)
                # 翻訳中インジケーターが消えている
                assert page.locator("#tail-progress").count() == 0

                # 4. 視線ジャンプなし: 新着字幕が届いても既存カードの fontSize と height が変わらない
                before_metrics = page.locator('#cards .card[data-seq="1"]').evaluate("""card => ({
                    fontSize: getComputedStyle(card.querySelector('.text')).fontSize,
                    height: card.getBoundingClientRect().height,
                    timeText: card.querySelector('.time').textContent,
                    createdAt: card.dataset.createdAt,
                })""")
                assert before_metrics["createdAt"] == fixed_time.isoformat()

                call(emit_utterances(2, 3))
                page.locator('#cards .card[data-seq="4"]').wait_for(state="visible", timeout=5000)
                after_metrics = page.locator('#cards .card[data-seq="1"]').evaluate("""card => ({
                    fontSize: getComputedStyle(card.querySelector('.text')).fontSize,
                    height: card.getBoundingClientRect().height,
                })""")
                assert after_metrics["fontSize"] == before_metrics["fontSize"]
                assert abs(after_metrics["height"] - before_metrics["height"]) < 0.5

                # 5. 150件到達でライブ DOM 上限（<= 100件、90件）と「古い履歴を読み込む」のスクロール維持
                call(emit_utterances(5, 146))
                page.wait_for_function(
                    'document.querySelectorAll("#cards .card").length === 90 && '
                    'document.querySelector("#cards .card:last-of-type")?.dataset.seq === "150"',
                    timeout=10000,
                )
                assert page.locator("#cards .card").count() <= 100
                load_older = page.locator("#load-older-btn")
                assert load_older.count() == 1

                # 最上部へスクロールしてから「古い履歴を読み込む」を押しても表示中の先頭カード位置が飛ばない
                page.locator("#cards").evaluate("el => { el.scrollTop = 0; }")
                page.wait_for_function("state.following === false", timeout=5000)
                anchor_before = page.locator('#cards .card[data-seq="61"]').evaluate(
                    "el => el.getBoundingClientRect().top"
                )
                load_older.click()
                page.wait_for_function(
                    'document.querySelector("#cards .card")?.dataset.seq === "11"',
                    timeout=5000,
                )
                # 先頭に50件を読み込み、表示枠の末尾から50件を外す。重なる40件も順に残る。
                assert page.locator("#cards .card").evaluate_all(
                    "cards => cards.map(card => Number(card.dataset.seq))"
                ) == list(range(11, 101))
                anchor_after = page.locator('#cards .card[data-seq="61"]').evaluate(
                    "el => el.getBoundingClientRect().top"
                )
                assert abs(anchor_after - anchor_before) <= 2.0

                # 6. 上スクロール中の新着字幕で未読件数バッジが出ること
                call(emit_utterances(151, 3))
                page.wait_for_function(
                    'document.getElementById("latest-btn").textContent.includes("(3)")',
                    timeout=5000,
                )
                assert page.locator("#latest-btn").is_visible()

                # 「最新へ」で未読をリセットし、枠外の履歴と新着を順に表示する
                page.locator("#latest-btn").click()
                page.wait_for_function(
                    'state.following === true && document.querySelectorAll("#cards .card").length === 90',
                    timeout=5000,
                )
                assert page.locator("#latest-btn").is_hidden()
                assert page.locator("#cards .card").evaluate_all(
                    "cards => cards.map(card => Number(card.dataset.seq))"
                ) == list(range(64, 154))

                # 7. 切断時の手動「今すぐ再接続」ボタン & 再接続復元でのサーバー時刻保持
                async def drop_all_students():
                    for student in list(lesson.roster.students()):
                        await lesson.roster.retry(student)

                call(drop_all_students())
                page.locator("#reconnect-btn").wait_for(state="visible", timeout=5000)
                page.locator("#reconnect-btn").click()
                page.wait_for_function(
                    'document.getElementById("reconnect-btn").hidden === true && state.bannerKey === "live"',
                    timeout=5000,
                )

                # 別ページで last_seq=0 相当の再接続を行い、seq=1 のサーバー過去時刻が表示されることを確認
                rejoin_page = browser.new_page(viewport={"width": 420, "height": 760})
                rejoin_page.on("pageerror", lambda err: errors.append(str(err)))
                rejoin_page.goto(f"{base_url}/?code={JOIN_CODE}")
                rejoin_page.locator('#lang-options button[data-code="zh"]').click()
                rejoin_page.evaluate("""() => {
                    state.code = document.getElementById("code-input").value.trim();
                    connect(0);
                }""")
                rejoin_page.wait_for_function(
                    'state.captionRecovery.count >= 153',
                    timeout=10000,
                )
                # メモリ上の seq=1 がサーバーの固定過去時刻を保持している
                seq1_created = rejoin_page.evaluate(
                    "state.captionRecovery.captions.find(c => c.seq === 1)?.created_at"
                )
                assert seq1_created == fixed_time.isoformat()
                # 最古の履歴までさかのぼり、seq=1 の表示時刻が固定時刻のローカル表記と一致する
                rejoin_page.locator("#cards").evaluate("el => { el.scrollTop = 0; }")
                while rejoin_page.locator("#load-older-btn").count() > 0:
                    rejoin_page.locator("#load-older-btn").click()
                displayed_time = rejoin_page.locator('#cards .card[data-seq="1"] .time').inner_text()
                expected_time = rejoin_page.evaluate(
                    """iso => new Date(iso).toLocaleTimeString([], {
                        hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
                    })""",
                    fixed_time.isoformat(),
                )
                assert displayed_time == expected_time

                assert errors == []
                rejoin_page.close()
                page.close()
            finally:
                browser.close()
