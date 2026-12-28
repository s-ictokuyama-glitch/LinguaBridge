---
name: formal-verification
description: LinguaBridge の変更に対応する有界検証を選び、反例・破壊検査・基準結果を照合する。推論の再準備や先生の再参加を変更したときにも使う。
---

# 変更に対応する検証を選ぶ

製品の同期点は `91dd1bb4fbc7a49c28c5bfbe1f2a4a501187d0a8`。[検査別の範囲と破壊例](maintenance-91dd1bb.md) と各基準 JSON に結果を記録した。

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

- [推論起動](../../../scripts/formal/inference_startup.py) は暗黙の起動待ち60列、明示した初回準備2列、実プロセスの復旧8条件を確認する。[子プロセスの再準備](../../../server/inference_process.py) 中と明示した初回 warmup 中は先頭要求の実行時間を保ち、暗黙の初回起動や通常の待ち行列には同じ猶予を設けない。準備を0.45秒保留した後も0.3秒の要求が通り、実行中の停止には期限が効くことを調べる。復旧では要求1秒・準備5秒で発話3・4の英中字幕を照合する。先生の通知は再準備失敗後も `repreparing` を保ち、成功後にだけ `ready` に戻る。[基準結果](../../../scripts/formal/inference_startup_baseline.json) で先頭訳の欠落と復旧の誤通知を含む7種類の破壊と復元を確認する。
- [先生再参加](../../../scripts/formal/teacher_page_rejoin_baseline.json) は10条件、4破壊と復元を確認する。切断と停止が重なる順序は上の `test_shutdown_preserves_peer_close_and_closes_open_websocket` が固定する。切断中の接続は1000を保ち、別の接続は1012で閉じる。再読み込みは実モデルでも `teacher_page_rejoin.py --real --case reload live running` と `reload paused running` を試す。

## 先生の送信待ちと授業終了時の記録

`scripts/formal/run.py --name client-delivery lesson-recording --run` で実行する。送信容量2〜4の全ての任意通知の並びで、最古の任意通知だけを間引き、確定通知を順に送ることを調べる。必須通知だけで溢れた場合は1013で切断する。

記録の `--suite ending` は英中各方向で、言語切替・再参加・混雑・終了・停止の順を変える38条件を調べる。記録待ちは通常0.05秒、確定書き込みと再参加が重なる場合などは0.2秒。同じ言語に切り替えた生徒2人がともに再参加し、片方だけが変更を取り消す場合にも、他方が受信した訳を照合する。匿名の接続で同じ発話・言語を要求したときは本人の識別を仮定しない。終了前に受け付けた切替訳は配信後の JSONL と Markdown に残す。確定書き込み中に初めて要求した閲覧用の訳は配信しても記録に加えない。次時限の開始も確認する。

`--suite append` は英中の追記順を変え、UTF-8の途中で途切れた末尾から直接確定する場合と、次の追記が失敗してさらに後の追記で回復する場合を調べる。確定前の行順と確定後の集約結果を照合する。実機のファイルシステムや長時間の負荷は別途検査する。

## 音声と字幕の境界

```powershell
.venv/Scripts/python.exe scripts/formal/run.py --name vad-segmentation turn-assembly teacher-lifecycle client-delivery --run
```

発話の開始と継続の判定を分け、強制分割後に残る音声も数える。早期分割では前半の発話終端から後半の音声を待った時間も照合する。先生の交代は旧接続の終了を保留したまま新しい先生が操作できるか、音声確定中に交代した先生に確定後の状態が届くかを調べる。

```powershell
.venv/Scripts/python.exe scripts/formal/run.py --name microphone-sample-rates teacher-audio hymt-translation school-access --run
node --test tests/audio_worklet.cjs tests/teacher_audio_controls.cjs tests/issue_271_student_ui.cjs
```

マイクは逆相、独立音、強弱の異なる二声の入力順を対照する。混雑時は終了と一時停止を分けて送信順を照合する。Hy-MT2 は生成を制御して英中の字幕と再送を照合する。中国語の解答欄では通常の生成が同じ訳を返しても原文の語順を区別する。参加案内では転送ヘッダーを変えても公開先の生徒用 URL を返すか調べる。

字幕は送信した JSON と描画後のカードの両方を調べる。次の描画を待ち、最新90件から先頭まで50件ずつ戻る。下端へスクロールして最新まで進み、各区間の本文、番号、言語、未訳表示を照合する。末端で残りが50件未満なら移動幅を縮める。

```powershell
.venv/Scripts/python.exe scripts/formal/lesson_liveness.py --mutation-check --screens .audit/screens.json --json .audit/lesson.json
.venv/Scripts/python.exe scripts/formal/lesson_liveness_view.py .audit/screens.json --mutation-check
.venv/Scripts/python.exe scripts/formal/lesson_liveness_real.py --screens .audit/real-screens.json --json .audit/real-lesson.json
.venv/Scripts/python.exe scripts/formal/lesson_liveness_view.py .audit/real-screens.json --mutation-check
```

実モデルを使う追加検査はリポジトリ直下から `.venv/Scripts/python.exe scripts/formal/<ファイル名>` で実行する。ローカルのモデルと日本語音声の fixture が必要。英中の実翻訳が必要な検査では、日本語原文への代替表示を翻訳成功に数えない。

- `classroom_language_demand.py --real` と `idle_inference_recovery.py --real` で言語別の配信と再起動を確認する。3言語の順番と直前2件の文脈は制御した検査で確認する。
- `asr_overload_real.py`、`live_audio_gap_real.py`、`morph_silence_real.py`、`translation_backpressure_real.py` で過負荷と無音後の回復を確認する。
- `lesson_audio_boundary_real.py` と `teacher_audio_resume_real.py` はそれぞれ `--action end` と `--action pause` を実行する。終了後は時刻の起点をリセットし、一時停止後は維持する。

## 基準を更新する

1. 変更前の出力を保存する。登録された `SYNC_COMMIT` から対象実装の差分を読み、呼出し先、状態を変更する処理、上限を照合する。実装で再現できる反例は残す。例外と外側の監視期限超過を破壊の検出に数えない。
2. 一時コピーで対象の性質を壊し、指定の違反で失敗し、復元すると成功することを確認する。実行不能な検査の同期点は進めない。
3. 全件の同期には `--list` にある各検査と保存先を使う。参加制限は `ws_teacher_ingress.py --mutation-check --join-limit-check`、Silero は `silero_lesson.py --native-only --mutation-check`、先生音声は `teacher_audio_browser.py --json .audit/teacher-audio-browser.json` も実行する。授業継続は `lesson_liveness.py` と `lesson_liveness_real.py` の `--screens` 出力をそれぞれ `lesson_liveness_view.py` に渡して表示の破壊検査まで行う。
4. 検証した製品コミットをレジストリ、同期点を持つ検証器、保存する JSON の `sync_commit` に揃える。PIDや時刻は各実測値を使い、ローカルの絶対パスは相対化する。実時間の性能とリプレイは別の測定記録として扱う。最後に `--check` とリポジトリ契約テストを実行する。
