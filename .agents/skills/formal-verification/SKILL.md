---
name: formal-verification
description: LinguaBridge の変更に対応する有界検証を選び、反例・破壊検査・基準結果を照合する。推論の再準備や先生の再参加を変更したときにも使う。
---

# 変更に対応する検証を選ぶ

製品の同期点は `5cb0687de6eb0a9641beed2e7a16e6f486628bdb`。[検査別の範囲と破壊例](maintenance-5cb0687.md) と各基準 JSON に結果を記録した。

リポジトリ直下で Python 3.12 の開発環境を使う。確認した版は Python 3.12.10、Node.js 24.22.3、Playwright 1.64.1。ブラウザー検査は Microsoft Edge を使う。

```powershell
.venv/Scripts/python.exe scripts/formal/run.py --check
.venv/Scripts/python.exe scripts/formal/run.py --list
.venv/Scripts/python.exe scripts/formal/run.py --git-diff HEAD --run
```

コミット済みの変更は `HEAD` を比較元に置き換える。ファイルを指定する場合は `--for` を使う。対象と依存ファイルは [レジストリ](../../../scripts/formal/run.py) を参照する。`--check` は登録と基準結果の整合性だけを調べる。実行には `--run` が必要。各検査の終了コードと JSON の `status` を両方読む。

## 推論再準備と先生再参加

```powershell
.venv/Scripts/python.exe scripts/formal/run.py --name inference-startup teacher-page-rejoin --run
.venv/Scripts/python.exe -m pytest -q tests/unit/test_inference_process.py tests/integration/test_serving.py
```

- [推論起動](../../../scripts/formal/inference_startup_baseline.json) は準備待ちの60列と実プロセス8条件を確認する。[子プロセスの再準備](../../../server/inference_process.py) では、終了した子の回収後やアイドル解放後に再起動を始める要求に残り時間があれば、準備中はその残り時間を保つ。初回の準備や待ち行列には同じ猶予を仮定しない。未解放の warmup では、`slow_recovery` を記録した子が発話3・4を処理し、英中両方に字幕が届くことを確認する。要求1秒・準備5秒は検証用の条件。5種類の破壊のうち `charge_recovery_to_request` で発話3が欠け、復元後は通ることを確認する。
- [先生再参加](../../../scripts/formal/teacher_page_rejoin_baseline.json) は10条件、4破壊と復元を確認する。切断と停止が重なる順序は上の `test_shutdown_preserves_peer_close_and_closes_open_websocket` が固定する。切断中の接続は1000を保ち、別の接続は1012で閉じる。再読み込みは実モデルでも `teacher_page_rejoin.py --real --case reload live running` と `reload paused running` を試す。

## 音声と字幕の境界

```powershell
.venv/Scripts/python.exe scripts/formal/run.py --name vad-segmentation turn-assembly teacher-lifecycle client-delivery --run
```

発話の開始と継続の判定を分け、強制分割後に残る音声も数える。先生の交代は旧接続の終了を保留したまま新しい先生が操作できるかを調べる。字幕は送信した JSON と描画後のカードの両方を調べる。受信済みでも画面の更新は次のフレームまで遅れ得る。

実モデルを使う追加検査はリポジトリ直下から `.venv/Scripts/python.exe scripts/formal/<ファイル名>` で実行する。ローカルのモデルと日本語音声の fixture が必要。英中の実翻訳が必要な検査では、日本語原文への代替表示を翻訳成功に数えない。

- `classroom_language_demand.py --real` と `idle_inference_recovery.py --real` で言語別の配信と再起動を確認する。3言語の順番と直前2件の文脈は制御した検査で確認する。
- `asr_overload_real.py`、`live_audio_gap_real.py`、`morph_silence_real.py`、`translation_backpressure_real.py` で過負荷と無音後の回復を確認する。
- `lesson_audio_boundary_real.py` と `teacher_audio_resume_real.py` はそれぞれ `--action end` と `--action pause` を実行する。終了後は時刻の起点をリセットし、一時停止後は維持する。

## 基準を更新する

1. 変更前の出力を保存する。登録された `SYNC_COMMIT` から対象実装の差分を読み、呼出し先、状態を変更する処理、上限を照合する。実装で再現できる反例は残す。例外と外側の監視期限超過を破壊の検出に数えない。
2. 一時コピーで対象の性質を壊し、指定の違反で失敗し、復元すると成功することを確認する。実行不能な検査の同期点は進めない。
3. 全件の同期には `--list` にある各検査と保存先を使う。参加制限は `ws_teacher_ingress.py --mutation-check --join-limit-check`、Silero は `silero_lesson.py --native-only --mutation-check`、先生音声は `teacher_audio_browser.py --json .audit/teacher-audio-browser.json` も実行する。授業継続は `lesson_liveness.py` と `lesson_liveness_real.py` の `--screens` 出力をそれぞれ `lesson_liveness_view.py` に渡して表示の破壊検査まで行う。
4. 検証した製品コミットをレジストリ、同期点を持つ検証器、保存する JSON の `sync_commit` に揃える。PIDや時刻は各実測値を使い、ローカルの絶対パスは相対化する。実時間の性能とリプレイは別の測定記録として扱う。最後に `--check` とリポジトリ契約テストを実行する。
