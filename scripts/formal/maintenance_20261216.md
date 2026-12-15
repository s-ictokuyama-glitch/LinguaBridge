# 2026年12月16日　形式検証の同期記録

`localServer2` の `9a094d023d035a61709f5a139b360b1ef9741c52` を Windows、Python 3.12.10、Node.js 24.22.3 で検査した。34件のうち11件は検証器または実装との対応を更新し、23件は従来の検査内容が現在の実装と一致した。検査範囲を狭めたものはない。製品コードは変更していない。

## 実行結果と判定

更新前は主検査34本と追加4本のうち36本が成功した。更新後は37本が同じ一巡で成功し、残りの1本は単独で成功した。実モデルや画面を使う追加の15コマンドも成功した。次の3件を区別する。

- **授業の継続性（検証器のずれ）**　更新前の `lesson-endurance` は `mutation site changed: double_deadline` で停止した。#248（`4d3771b`）が待機を `wait_for` から `asyncio.timeout` へ移したため、旧破壊が成立しなかった。新しい期限を2倍にする破壊と50 ms延ばす破壊をどちらも `positive_deadline` で検出した。
- **先生ページの再参加（初回の原因は未確定）**　更新前に `InvalidState: connection is closing` が一度発生した。スタックが残らず発生箇所を確定できなかった。検証器が本番の `_serve` と違って終了前に `Lesson.shutdown` を待たない差を解消し、例外のトレースを残すようにした。更新後の全検査を2回実行し、各回とも10条件、4破壊、復元後の再探索に成功した。実モデルでも配信中と一時停止中の再読込に成功した。
- **推論起動（並行実行時の欠落、原因は未確定）**　更新前は成功した。更新後に他の検査と並行した際、ASRのウォームアップ停止を模した破壊から戻した対照で子プロセスを回収した後、ID 3 の認識呼出しと英中字幕がなく、ID 4 だけが届いた。検査は `startup deadline mutation failed` で停止した。期限1秒、準備5秒のまま他の検査終了後に単独で実行し、60列、実プロセス8件、4破壊、復元、全子プロセスの回収が成功した。基準JSONはこの単独実行分。並行負荷時にも安定するかは未確認。

製品の不具合として再現できた反例はない。後二者の初回原因は、検証器のずれとも製品の不具合とも断定できない。

## 検証内容を変えた理由

- **推論期限**　従来は同時境界で成功と期限切れの両方を許していた。#248 の [回帰テスト](../../tests/unit/test_inference.py) `test_deadline_expires_before_the_caller_resumes_with_a_completed_result` が、呼出し側の復帰前に期限が来れば結果が完了済みでも期限切れになることを定めた。仮想時計の両通知順で0.9秒は成功、1.0秒と1.1秒は期限切れとし、後続要求の成功も引き続き確認する。
- **配信停止**　#246（`b63542c`）で障害時の切断応答待ちに期限が入った。排出前と排出中の2例で、仮想時刻0.5秒と1.1秒の切断状態と `aclose` の完了を観測する。無期限待ちと待機省略の双方を検出した。
- **授業記録**　#254（`52520ab`）の `RecordingFiles.stage` と `_restore` に合わせた。暫定保存後に遅延認識を完了させ、既存のJSONLと日本語Markdownの置換直後にそれぞれ障害を入れる。全ファイルの元のバイト列と再試行後の授業への所属を照合し、復元の省略を検出した。先生の保存再試行の手順にも検査の分担を明記した。
- **無音境界**　#219（`b17e674`）に沿って短音後の31枠では確定しないことを観測し、直前の無音を流用する破壊を検出した。#245（`d92483c`）で同じ16枠に達する500/500 msと500/512 msの2列を加え、同時境界の欠落を検出した。
- **復元とライブ配信**　#241（`5441140`）で履歴復元が接続単位になり、FIFOはライブ専用に分離された。既に実装を直接通す検証器と照合し、字幕復元の `cancel_history` と待ち件数の説明、生徒継続の図と基準を更新した。深さと候補2,801列は同じで、合法列は1,083から1,108、非合法列は1,718から1,693になった。
- **参照先**　授業音声境界はモデル構築の移動（`910482e`）、先生音声はブラウザー試験用ヘルパーの移動（`f04f458`、`6c8abbe`）、VADは強制分割・無音処理の分割（`d595f37`、`b17e674`、`d92483c`）に追従した。実装を直接呼ぶ既存の操作列を維持した。

## 検査別の結果

各行のリンク先に再実行コマンド、対象関数、入力の上限と対象外を記載した。「一致」は同期点や実行環境、基準出力だけを更新したもの。「更新」は上記の対応を含む。破壊は一時コピーなどで行い、検出例を1つずつ示す。追加分は表示、実ONNX、参加制限の各検査。旧起点から同期先までの対象パスの履歴から、検証ファイル自体を除いたコミットを末列に示す。複数行に共通する履歴を次の2組にまとめた。

- A　54577cf 52520ab 4d3771b b63542c d92483c fa36641 5441140 89ea5be dfb0bda
- B　910482e 1e174d7 0037261

| 検査 | 判定 | 成功した再実行の範囲 | 破壊の検出数と例 | 旧起点 | 確認した変更 |
|---|---|---|---|---|---|
| [asr-backlog](../../.agents/skills/asr-backlog/SKILL.md) | 一致 | 合法4,981 / 22,621 | 5例、`ignore_active` | `4efcb9f` | d92483c dfb0bda b17e674 a73c99b 009ce93 d595f37 |
| [asr-overload-recovery](../../.agents/skills/asr-overload-recovery/SKILL.md) | 一致 | 129列、破棄あり78列 | 8例、`forget_active` | `11deec4` | A B b17e674 a73c99b 009ce93 |
| [caption-recovery](../../.agents/skills/caption-recovery/SKILL.md) | 更新 | 1,568列 | 7例、`drop_retarget` | `1e174d7` | 4d3771b 97051b1 b63542c 5441140 dfb0bda 8534c40 |
| [classroom-language-demand](../../.agents/skills/classroom-language-demand/SKILL.md) | 一致 | 290列 | 7例、`skip_empty_class` | `734b4a8` | A B |
| [client-delivery](../../.agents/skills/client-delivery/SKILL.md) | 更新 | 合法1,211 / 9,362、固定4件 | 12例、`unbounded_close` | `4efcb9f` | b63542c 5441140 dfb0bda 1e174d7 11deec4 |
| [continuous-speech](../../.agents/skills/continuous-speech/SKILL.md) | 一致 | 162列、仮想50分 | 9例、`drop_carry` | `ea925f9` | A B b17e674 a73c99b 009ce93 11deec4 d595f37 |
| [haas-decode](../../.agents/skills/haas-decode/SKILL.md) | 一致 | 終端2,973、分割33 | 12例、`no_symbol_limit` | `d595f37` | A B b17e674 a73c99b 009ce93 11deec4 |
| [hymt-translation](../../.agents/skills/hymt-translation/SKILL.md) | 一致 | 128列 | 3例、`wrong_language` | `0fc3bc5` | A B b17e674 a73c99b 009ce93 11deec4 |
| [idle-inference-recovery](../../.agents/skills/idle-inference-recovery/SKILL.md) | 一致 | 16列 | 3例、`wrong_teacher_seq` | `0037261` | A 910482e 1e174d7 |
| [inference-lifecycle](../../.agents/skills/inference-lifecycle/SKILL.md) | 一致 | 1,850列、実スレッド4件 | 6例、`parallel_workers` | `4efcb9f` | 4d3771b fa36641 5441140 dfb0bda 910482e 1e174d7 11deec4 |
| [inference-startup](../../.agents/skills/inference-startup/SKILL.md) | 一致 | 60列、実プロセス8件（単独） | 4例、`cancel_shared_startup` | `4efcb9f` | B 4d3771b fa36641 5441140 dfb0bda 11deec4 |
| [lesson-audio-boundary](../../.agents/skills/lesson-audio-boundary/SKILL.md) | 更新 | 256列 | 6例、`drop_flushed_audio` | `009ce93` | A B b17e674 db2a1bd a73c99b |
| [lesson-endurance](../../.agents/skills/lesson-endurance/SKILL.md) | 更新 | 期限6件、仮想50分8構成、実プロセス4件 | 6例、`accept_at_deadline` | `4efcb9f` | A B fa06577 fea02ad b17e674 a73c99b 009ce93 11deec4 d595f37 1840857 |
| [lesson-liveness](../../.agents/skills/lesson-liveness/SKILL.md) | 一致 | 合法413列、固定6件、表示12件、実字幕32件 | 6+2例、`stop_asr_after_16` | `4efcb9f` | B 2720a7d 4d3771b 97051b1 b63542c d92483c fa36641 5441140 dfb0bda 8534c40 b17e674 a73c99b 009ce93 11deec4 d595f37 |
| [lesson-recording](../../.agents/skills/lesson-recording/SKILL.md) | 更新 | 1,555列、遅延8件、保存4件、置換2件 | 4例、`skip_publication_rollback` | `4efcb9f` | 52520ab 4d3771b 5441140 dfb0bda 1e174d7 11deec4 1840857 |
| [live-audio-gap](../../.agents/skills/live-audio-gap/SKILL.md) | 一致 | 384列、仮想50分 | 7例、`forget_audio` | `6a02562` | A B |
| [microphone-sample-rates](../../.agents/skills/microphone-sample-rates/SKILL.md) | 一致 | 8レート、200件 | 5例、`round_ratio` | `c54869f` | A B 2f2dfab |
| [morph-lesson](../../.agents/skills/morph-lesson/SKILL.md) | 一致 | 1,548列、仮想50分2件 | 9例、`lose_boundary` | `1840857` | A B b17e674 a73c99b 009ce93 11deec4 d595f37 |
| [morph-silence](../../.agents/skills/morph-silence/SKILL.md) | 更新 | 74列 | 7例、`reuse_prior_silence` | `db2a1bd` | A B b17e674 |
| [school-access](../../.agents/skills/school-access/SKILL.md) | 一致 | 送信元3,703、公開10,626、制限4,891状態 | 30例、`source_guard_removed` | `4efcb9f` | fa36641 5441140 910482e 1840857 |
| [silero-lesson](../../.agents/skills/silero-lesson/SKILL.md) | 一致 | 341列、授業324件、実ONNX | 20+1例、`skip_model_call` | `c7d3851` | A B b17e674 a73c99b 009ce93 11deec4 d595f37 |
| [slow-student-continuity](../../.agents/skills/slow-student-continuity/SKILL.md) | 一致 | 180列 | 13例、`await_each_socket` | `f53aaf2` | A B b17e674 a73c99b 009ce93 11deec4 d595f37 |
| [student-continuity](../../.agents/skills/student-continuity/SKILL.md) | 更新 | 合法1,108 / 2,801 | 14例、`replay_before_live` | `b865923` | A B b17e674 a73c99b 009ce93 11deec4 d595f37 |
| [teacher-audio](../../.agents/skills/teacher-audio/SKILL.md) | 更新 | 24件、実Edge 3件 | 7例、`initial_context_never_resumed` | `2f2dfab` | A 2720a7d 6c8abbe 97051b1 f04f458 8534c40 |
| [teacher-audio-resume](../../.agents/skills/teacher-audio-resume/SKILL.md) | 一致 | 608列 | 5例、`send_while_stopped` | `2f2dfab` | A |
| [teacher-continuity](../../.agents/skills/teacher-continuity/SKILL.md) | 一致 | 210列 | 12例、`lose_disconnect_flush` | `7c6d2ba` | A B b17e674 a73c99b 009ce93 11deec4 d595f37 |
| [teacher-lifecycle](../../.agents/skills/teacher-lifecycle/SKILL.md) | 一致 | 668列 | 6例、`keep_old_teacher` | `4efcb9f` | b63542c fa36641 5441140 dfb0bda 910482e 1840857 |
| [teacher-microphone](../../.agents/skills/teacher-microphone/SKILL.md) | 一致 | 9,428 prefix | 8例、`stale_result_attaches` | `2f2dfab` | 変更なし |
| [teacher-page-rejoin](../../.agents/skills/teacher-page-rejoin/SKILL.md) | 更新 | 10件、実モデル2件 | 4例、`paused_start_disabled` | `2f2dfab` | A 2720a7d 97051b1 8534c40 |
| [teacher-recording-retry](../../.agents/skills/teacher-recording-retry/SKILL.md) | 更新 | 160列 | 14例、`disable_retry` | `69d06df` | 52520ab b63542c 5441140 dfb0bda 2f2dfab 32f740a db2a1bd |
| [translation-backpressure](../../.agents/skills/translation-backpressure/SKILL.md) | 一致 | 325列 | 6例、`block_teacher_input` | `32f740a` | A B |
| [turn-assembly](../../.agents/skills/turn-assembly/SKILL.md) | 一致 | 123,764列 | 12例、`drop_part` | `4efcb9f` | 5441140 dfb0bda 1840857 |
| [vad-segmentation](../../.agents/skills/vad-segmentation/SKILL.md) | 更新 | 129,768列 | 6例、`drop_carry` | `4efcb9f` | d92483c dfb0bda b17e674 a73c99b 009ce93 d595f37 |
| [ws-teacher-ingress](../../.agents/skills/ws-teacher-ingress/SKILL.md) | 一致 | 260列、参加制限28,586遷移 | 7+13例、`student_audio` | `4efcb9f` | fa36641 5441140 910482e 1840857 |

`teacher-recording-retry` の旧起点は squash 前のため、対象実装が同一の `1840857`（#196）から履歴をたどった。以前ファイル単位で記録していた起点は当該版を含むコミットに対応付けた。検証側では特に `33b0303` の破壊箇所の移動も確認した。

## 適用範囲

実装の有限探索、制御した時刻や障害、特定のブラウザーと音源による結果である。仮想50分の授業には実時間50分の性能測定を含めていない。学校LANや物理マイクの個体差、任意の入力長、すべてのOSスケジュール、ファイル置換中の電源断は保証しない。診断ログ、測定精度、画面のスクロールや表示文言の変更は、各検査の対象状態と観測値への影響を確認した範囲に限る。
