"""性能受け入れ判定ロジック（scripts/acceptance.py）のユニットテスト（#17）。"""

from __future__ import annotations

import pytest

from scripts.acceptance import (
    LATENCY_MAX_LIMIT_S,
    DroppedAudio,
    LATENCY_MEDIAN_LIMIT_S,
    RSS_LIMIT_MB,
    judge,
    latency_drift,
    latency_stats,
    memory_trend,
    resource_trend,
    restore_gaps,
)


class TestLatencyStats:
    def test_none_on_empty(self):
        assert latency_stats([]) is None

    def test_median_p95_max(self):
        s = latency_stats([1000, 2000, 3000, 4000, 100000])
        assert s is not None
        assert s.count == 5
        assert s.median_s == 3.0
        assert s.max_s == 100.0
        assert s.p95_s == 100.0  # 上位5%＝最大寄り


class TestMemoryTrend:
    def test_none_when_too_few_samples(self):
        assert memory_trend([100, 200, 300]) is None

    def test_stable_memory_not_increasing(self):
        t = memory_trend([1000] * 20)
        assert t is not None
        assert not t.increasing
        assert t.peak_mb == 1000

    def test_clear_leak_flagged(self):
        # 前半 ~1000MB、後半 ~2000MB（+1000MB, +100%）→ 増加傾向
        rss = [1000.0] * 10 + [2000.0] * 10
        t = memory_trend(rss)
        assert t is not None
        assert t.increasing
        assert t.increase_mb >= 900

    def test_small_wobble_not_leak(self):
        # +50MB 程度のゆらぎはリークとみなさない（絶対閾値未満）
        rss = [1000.0] * 10 + [1050.0] * 10
        t = memory_trend(rss)
        assert t is not None
        assert not t.increasing


class TestJudge:
    def _ok_latency(self):
        return latency_stats([3000, 3500, 4000])

    def _ok_memory(self):
        return memory_trend([2000.0] * 20)

    def test_all_pass(self):
        v = judge(
            self._ok_latency(),
            self._ok_memory(),
            crashes=0,
            reconnect_failures=0,
            ran_seconds=2700,
            target_seconds=2700,
        )
        assert v.passed
        assert v.reasons == []

    @pytest.mark.parametrize(("delays", "rss", "failure"), [
        ([4999, 5001, 8000], 5000, "N-01"),
        ([5000, 5000, 8000], 5000, None),
        ([5000, 5001], 5000, "N-01"),
        ([1000, 2000, 8001], 5000, "N-01"),
        ([1000], 5000.000001, "N-05"),
    ])
    def test_judges_at_sample_precision(self, delays, rss, failure):
        verdict = judge(latency_stats(delays), memory_trend([rss] * 4),
                        crashes=0, reconnect_failures=0, ran_seconds=60, target_seconds=60)
        assert verdict.passed == (failure is None)
        if failure:
            assert any(failure in reason for reason in verdict.reasons)

    def test_median_over_budget_fails(self):
        over = latency_stats([6000, 6000, 6000])  # 6s > 5s
        v = judge(over, self._ok_memory(), crashes=0, reconnect_failures=0,
                  ran_seconds=2700, target_seconds=2700)
        assert not v.passed
        assert any(str(LATENCY_MEDIAN_LIMIT_S) in r for r in v.reasons)

    def test_max_over_budget_fails(self):
        over = latency_stats([3000, 3000, 9000])  # max 9s > 8s
        v = judge(over, self._ok_memory(), crashes=0, reconnect_failures=0,
                  ran_seconds=2700, target_seconds=2700)
        assert not v.passed
        assert any(str(LATENCY_MAX_LIMIT_S) in r for r in v.reasons)

    def test_memory_over_limit_fails(self):
        big = memory_trend([RSS_LIMIT_MB + 500.0] * 20)
        v = judge(self._ok_latency(), big, crashes=0, reconnect_failures=0,
                  ran_seconds=2700, target_seconds=2700)
        assert not v.passed
        assert any("N-05" in r for r in v.reasons)

    def test_crash_and_reconnect_failures_fail(self):
        v = judge(self._ok_latency(), self._ok_memory(), crashes=1,
                  reconnect_failures=2, ran_seconds=2700, target_seconds=2700)
        assert not v.passed
        assert any("クラッシュ" in r for r in v.reasons)
        assert any("切断復元失敗" in r for r in v.reasons)

    def test_incomplete_run_fails(self):
        v = judge(self._ok_latency(), self._ok_memory(), crashes=0,
                  reconnect_failures=0, ran_seconds=1000, target_seconds=2700)
        assert not v.passed
        assert any("完走" in r for r in v.reasons)

    def test_no_captions_fails(self):
        v = judge(None, self._ok_memory(), crashes=0, reconnect_failures=0,
                  ran_seconds=2700, target_seconds=2700)
        assert not v.passed
        assert any("caption" in r for r in v.reasons)


class TestLatencyDrift:
    """遅延ドリフト（#32）。長時間試験で「だんだん遅くなる」を機械判定する。"""

    def test_none_when_only_one_window(self):
        # 5分窓に1つしか入らない＝推移が取れない
        assert latency_drift([(t, 3000) for t in range(0, 200, 10)]) is None

    @pytest.mark.parametrize(("first", "last", "expected"), [
        ([1000], [2000], False),             # 絶対閾値と等しい
        ([1000], [2000, 2001], True),        # 中央値の差は1000.5ms
        ([2002], [3003], False),             # 相対閾値と等しい
        ([2002], [3003, 3004], True),        # 相対閾値を0.5ms超える
    ])
    def test_drift_uses_both_strict_limits(self, first, last, expected):
        drift = latency_drift([(0, ms) for ms in first] + [(300, ms) for ms in last])
        assert drift is not None
        assert drift.drifting is expected

    def test_stable_latency_not_drifting(self):
        samples = [(float(t), 3000) for t in range(0, 1800, 10)]
        d = latency_drift(samples)
        assert d is not None
        assert len(d.windows) == 6  # 1800s / 300s
        assert not d.drifting
        assert d.increase_s == 0.0

    def test_growing_latency_flagged(self):
        # 窓ごとに 1s ずつ増える（最初 1s → 最後 6s）
        samples = [(float(t), 1000 + (t // 300) * 1000) for t in range(0, 1800, 10)]
        d = latency_drift(samples)
        assert d is not None
        assert d.drifting
        assert d.first_median_s == 1.0
        assert d.last_median_s == 6.0

    def test_small_wobble_not_drift(self):
        # +0.3s のゆらぎは絶対閾値未満なのでドリフトとみなさない
        samples = [(float(t), 3000 + (300 if t >= 900 else 0)) for t in range(0, 1800, 10)]
        d = latency_drift(samples)
        assert d is not None
        assert not d.drifting

    def test_empty_windows_are_counted_not_averaged(self):
        # 300..600s に caption が1件も無い＝黙った窓。中央値には混ぜず件数だけ残す
        samples = [(float(t), 3000) for t in list(range(0, 300, 10)) + list(range(600, 900, 10))]
        d = latency_drift(samples)
        assert d is not None
        assert d.empty_windows == 1
        assert len(d.windows) == 2

    def test_post_duration_drain_samples_are_not_a_final_window(self):
        # 本試験終了後の drain は最後の翻訳を待つ猶予で、定常運転の時間窓ではない。
        # 少数の終了時字幕を「最後の5分」と比較すると偽のドリフトになる。
        samples = [(float(t), 100) for t in range(0, 1800, 10)]
        samples += [(1805.0, 1800), (1810.0, 2090)]
        d = latency_drift(samples, observation_s=1800)
        assert d is not None
        assert [w.index for w in d.windows] == list(range(6))
        assert d.last_median_s == 0.1
        assert not d.drifting


class TestResourceTrend:
    """スレッド・ハンドル・asyncioタスクのリーク検出（#32）。"""

    def test_none_when_too_few_samples(self):
        assert resource_trend("threads", [10, 10, 10]) is None

    def test_stable_not_growing(self):
        t = resource_trend("threads", [24.0] * 20)
        assert t is not None
        assert not t.growing
        assert t.peak == 24.0

    def test_monotonic_growth_flagged(self):
        # 30 → 90（+60本, +200%）＝明らかなリーク
        t = resource_trend("handles", [30.0] * 10 + [90.0] * 10)
        assert t is not None
        assert t.growing
        assert t.increase == 60.0

    def test_small_wobble_not_leak(self):
        # +5 程度のゆらぎは絶対閾値未満
        t = resource_trend("tasks", [40.0] * 10 + [45.0] * 10)
        assert t is not None
        assert not t.growing


class TestJudgeEndurance:
    """長時間試験の追加判定（#32）。既存の N-01/N-05 の意味は変えない。"""

    def _ok(self, **kw):
        return judge(
            latency_stats([3000, 3500, 4000]),
            memory_trend([2000.0] * 20),
            crashes=0,
            reconnect_failures=0,
            ran_seconds=3600,
            target_seconds=3600,
            **kw,
        )

    def test_drift_and_resources_are_optional(self):
        assert self._ok().passed  # 既存の呼び出し形は不変

    def test_drifting_latency_fails(self):
        drift = latency_drift([(float(t), 1000 + (t // 300) * 1000) for t in range(0, 1800, 10)])
        v = self._ok(drift=drift)
        assert not v.passed
        assert any("ドリフト" in r for r in v.reasons)

    def test_growing_resource_fails(self):
        growing = resource_trend("handles", [30.0] * 10 + [90.0] * 10)
        v = self._ok(resources=[growing])
        assert not v.passed
        assert any("handles" in r for r in v.reasons)

    def test_dropped_audio_fails(self):
        v = self._ok(dropped=DroppedAudio(segments=3, seconds=7.5))
        assert not v.passed
        assert any("破棄" in r for r in v.reasons)

    def test_rejected_frames_fail_separately(self):
        """容量側の破棄と不正入力側の破棄は別の理由として出る。"""
        v = self._ok(dropped=DroppedAudio(frames_rejected=2))
        assert not v.passed
        assert any("上限超過" in r for r in v.reasons)
        assert not any("処理が追いつかなかった" in r for r in v.reasons)

    def test_no_loss_passes(self):
        assert self._ok(dropped=DroppedAudio()).passed

    def test_healthy_endurance_passes(self):
        drift = latency_drift([(float(t), 3000) for t in range(0, 1800, 10)])
        stable = [resource_trend("threads", [24.0] * 20), resource_trend("tasks", [40.0] * 20)]
        v = self._ok(drift=drift, resources=stable, dropped=DroppedAudio())
        assert v.passed


class TestRestoreGaps:
    """切断注入下の復元判定（#35）。

    再接続の差分復元が本当に効いているかは、**生徒ごとに**「自分の言語で配信された
    seq を全部持っているか」でしか見えない。`(seq, lang)` で重複排除した集合では
    「誰かが受け取った」しか分からない。
    """

    def test_no_gaps_when_everyone_got_everything(self):
        r = restore_gaps(
            {"s0": {1, 2, 3}, "s1": {1, 2, 3}},
            {"s0": "en", "s1": "en"},
            {"en": {1, 2, 3}},
        )
        assert r.gaps == 0
        assert r.beyond_history == 0
        assert r.complete
        assert r.by_student == {
            "s0": {
                "lang": "en", "received": 3, "published": 3,
                "recoverable": 3, "gaps": 0, "beyond_history": 0,
            },
            "s1": {
                "lang": "en", "received": 3, "published": 3,
                "recoverable": 3, "gaps": 0, "beyond_history": 0,
            },
        }

    def test_gap_inside_the_history_window_is_a_failure(self):
        # seq=2 だけ欠けている。履歴上限(50)の内側なので復元されるべきだった
        r = restore_gaps({"s0": {1, 3}}, {"s0": "en"}, {"en": {1, 2, 3}})
        assert r.gaps == 1
        assert r.beyond_history == 0
        assert not r.complete
        assert r.worst_student == "s0"
        assert r.by_student["s0"]["gaps"] == 1

    def test_gap_beyond_the_history_window_is_expected(self):
        """`history_resend` を超える欠落は仕様どおり（`joined.history_from` の契約）。

        ここを不合格にすると、長い切断を注入するほど落ちる＝判定の意味が反転する。
        """
        published = set(range(1, 101))
        # 最新50件(51..100)は全部あり、さらに 41..50 も持っている。欠けているのは
        # 1..40 で、これは復元対象の外
        got = set(range(41, 101))
        r = restore_gaps({"s0": got}, {"s0": "en"}, {"en": published}, history_limit=50)
        assert r.gaps == 0, "履歴の外の欠落を不合格にしてはいけない"
        assert r.beyond_history == 40
        assert r.complete

    def test_gap_inside_the_window_fails_even_if_older_ones_are_forgiven(self):
        """新しい側が欠けていれば、古い側が許されていても失敗になる。"""
        published = set(range(1, 101))
        got = set(range(61, 101))  # 51..60 が欠けている＝復元対象の内側
        r = restore_gaps({"s0": got}, {"s0": "en"}, {"en": published}, history_limit=50)
        assert r.gaps == 10
        assert r.beyond_history == 50
        assert not r.complete

    def test_boundary_of_the_history_window(self):
        published = set(range(1, 101))
        # 最新50件は復元対象。51番目に古いものから外側
        r = restore_gaps({"s0": set(range(51, 101))}, {"s0": "en"}, {"en": published},
                         history_limit=50)
        assert r.gaps == 0 and r.beyond_history == 50

    def test_language_a_student_did_not_choose_is_not_counted(self):
        r = restore_gaps(
            {"s0": {1, 2}}, {"s0": "en"}, {"en": {1, 2}, "zh": {3, 4}}
        )
        assert r.gaps == 0

    def test_none_without_students(self):
        assert restore_gaps({}, {}, {"en": {1}}) is None


class TestJudgeRestore:
    def _ok(self, **kw):
        return judge(
            latency_stats([3000]),
            memory_trend([2000.0] * 20),
            crashes=0,
            reconnect_failures=0,
            ran_seconds=2700,
            target_seconds=2700,
            **kw,
        )

    def test_restore_is_optional(self):
        assert self._ok().passed

    def test_gaps_fail(self):
        r = restore_gaps({"s0": {1, 3}}, {"s0": "en"}, {"en": {1, 2, 3}})
        v = self._ok(restore=r)
        assert not v.passed
        assert any("復元されなかった" in x for x in v.reasons)

    def test_complete_restore_passes(self):
        r = restore_gaps({"s0": {1, 2, 3}}, {"s0": "en"}, {"en": {1, 2, 3}})
        assert self._ok(restore=r).passed
