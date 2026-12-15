# 授業記録の有界検証

34件の対象、前回の同期点、検出した破壊の例と再実行結果は [2026年12月16日の同期記録](maintenance_20261216.md) にまとめた。

発話と発話の間に音声認識・翻訳の子プロセスが終了したとき、次の一文から先生と英中の生徒に字幕が届くかは [idle-inference-recovery](../../.agents/skills/idle-inference-recovery/SKILL.md) で検証する。翻訳キャッシュが欠落を覆う条件と、出荷モデルでの再現手順も含む。

マイクのサンプルレートによって音声が欠けたり字幕が遅れたりするときは [microphone-sample-rates](../../.agents/skills/microphone-sample-rates/SKILL.md) を使う。8種類の入力レートでパケットの送信時刻と波形を照合し、44.1 kHzの50分相当の入力と出荷モデルでの日本語3発話を英中字幕まで通す。

翻訳待ちが満杯になり、音声認識の容量も使い切る授業は [translation-backpressure](../../.agents/skills/translation-backpressure/SKILL.md) で検証する。受理できた音声、先生への破棄通知、容量が空いた後の英中字幕を照合する。

配信中に先生ページを再読み込みしたり、別タブに交代したりすると字幕が止まる場合は [teacher-page-rejoin](../../.agents/skills/teacher-page-rejoin/SKILL.md) を使う。実際の Edge で再参加後に2発話を入力し、先生の音声パケットと英中の生徒画面を照合する。

先生が文の途中で黙り、その直後に短い音を拾ったときは [morph-silence スキル](../../.agents/skills/morph-silence/SKILL.md) を使う。次の発話を待たずに、保留していた原文と英中の字幕が届くかを検査する。

先生ページが100 msのパケットを作る途中や、完成した音声の配送を待つ間に授業を止めた場合は [teacher-audio-resume](../../.agents/skills/teacher-audio-resume/SKILL.md) を使う。停止中の会話が再開後の英中字幕に混ざらないかを、実Workletと出荷モデルで追跡できる。

一時停止や授業終了の直前に残った短い音が、再開後の発話や英中字幕に混ざらないかを [lesson-audio-boundary スキル](../../.agents/skills/lesson-audio-boundary/SKILL.md) で検証する。先生の100 ms入力と既定の発話開始条件を組み合わせた全探索と、日本語音声・出荷モデルでの再現手順がある。

ASR の音声待ちが満杯になった授業は [asr-overload-recovery スキル](../../.agents/skills/asr-overload-recovery/SKILL.md) で検証する。どの発話を破棄したかを入力から予測し、空きが戻った後の発話まで先生の確定原文と英中の字幕を照合する。

既定Haas ONNXの認識ループが前進し、次の音声も英中字幕まで処理できることは [haas-decode スキル](../../.agents/skills/haas-decode/SKILL.md) と [検証範囲](haas_decode.md) を参照する。モデル出力の2,973列を実コードで全列挙し、PCM分割と字幕への結合を確認する。

30秒以上話し続けた場合の音声の強制分割・持越しからmorphの英中字幕までの継続は [continuous-speechスキル](../../.agents/skills/continuous-speech/SKILL.md) と [検証範囲](continuous_speech.md) を参照する。既定Sileroの32ms処理で分割境界を調べ、50分の無音を挟まない仮想入力を検査する。

出荷設定のSileroの状態・文脈・32ms処理からmorphの英中字幕までの継続は [silero-lessonスキル](../../.agents/skills/silero-lesson/SKILL.md) と [検証範囲](silero_lesson.md) を参照する。ONNX境界の有限入力、50分仮想授業、本物ONNXとの固定入力比較を分けて確認する。

通信の遅い生徒や送信に失敗する生徒がいても、音声入力から正常な英中生徒への字幕配信が続くことは [slow-student-continuity スキル](../../.agents/skills/slow-student-continuity/SKILL.md) と [検証範囲](slow_student_continuity.md) を参照する。送信処理の単体検査と、送信正常を仮定する授業全体の検査の間を扱う。

生徒の再接続・言語切替による履歴復元中も、新着PCMから英中字幕まで継続することは [student-continuity スキル](../../.agents/skills/student-continuity/SKILL.md) と [検証範囲](student_continuity.md) を参照する。復元とライブの優先順位、MT満杯からの再開、1013切断後の回収、50分の仮想音声入力を検査する。

既定morphの文中断片が長無音・文末・一時停止で確定し、英中字幕まで継続することは [morph-lesson スキル](../../.agents/skills/morph-lesson/SKILL.md) と [検証範囲](morph_lesson.md) を参照する。ASR・MT完了順の有限探索と、発話ごとに排出を待たない50分仮想入力を検査する。

既存14検証の同期履歴、再実行結果、検証器の修正は [2026年11月14日の同期記録](maintenance_20261114.md) を参照する。

その後に追加したマイク再取得・切替の競合は [teacher-microphone スキル](../../.agents/skills/teacher-microphone/SKILL.md)、先生画面の終了ボタンからの保存再試行は [teacher-recording-retry スキル](../../.agents/skills/teacher-recording-retry/SKILL.md) を使う。選定理由、探索範囲、基準結果は [先生操作の追加検証](teacher_controls.md) を参照する。

先生ページの音声処理休止・マイク終了後の再開、実Workletの50分PCMから英中字幕までの継続は [teacher-audio スキル](../../.agents/skills/teacher-audio/SKILL.md) を使う。正常な音声入力と、休止・終了後の復旧を分けて検査する。

推論プロセスの準備中の期限・取消し・停止と、授業途中の再生成でモデル準備が永久停止した場合の字幕継続は [inference-startup 検証](inference_startup.md) と [スキル](../../.agents/skills/inference-startup/SKILL.md) を使う。準備が遅くても完了すれば復帰する対照と、永久停止後の準備期限による自動復旧を分けて確認する。

50分の連続入力、正の推論期限、永久ハング後の字幕再開・終了は [lesson-endurance 検証](lesson_endurance.md) と [スキル](../../.agents/skills/lesson-endurance/SKILL.md) を使う。仮想時間、プロセスの復旧、実モデルの50分計測を分ける。Issue #180の修正と実モデルでの停止確認は [推論ハング復旧の実行記録](inference_recovery_run.md) にある。

音声入力から翻訳字幕までの反復、MT満杯後の再開、失敗後の継続は [lesson-liveness 検証](lesson_liveness.md) と [スキル](../../.agents/skills/lesson-liveness/SKILL.md) を使う。実モデル32回と生徒画面の確認コマンドも含む。

字幕の再接続復元は別の [caption-recovery 検証](caption_recovery.md) と [スキル](../../.agents/skills/caption-recovery/SKILL.md) を使う。
ASR待ち行列の容量・順序・キャンセル後の排出は [asr-backlog 検証](asr_backlog.md) と [スキル](../../.agents/skills/asr-backlog/SKILL.md) を使う。
接続ごとの送信順序・障害時の1013切断・他接続への影響は [client-delivery 検証](client_delivery.md) と [スキル](../../.agents/skills/client-delivery/SKILL.md) を使う。
先生交代・切断・自動停止と再開は [teacher-lifecycle 検証](teacher_lifecycle.md) と [スキル](../../.agents/skills/teacher-lifecycle/SKILL.md) を使う。
認識断片の Turn 組立・確定条件・途中字幕の ID と版番号は [turn-assembly 検証](turn_assembly.md) と [スキル](../../.agents/skills/turn-assembly/SKILL.md) を使う。
音声の強制分割・受信チャンクの端数・flush をまたぐ PCM の保持は [vad-segmentation スキル](../../.agents/skills/vad-segmentation/SKILL.md) を使う。
WebSocket での先生の音声入力・授業操作・記録切替の権限は [ws-teacher-ingress スキル](../../.agents/skills/ws-teacher-ingress/SKILL.md) を使う。
推論の期限切れ・キャンセル・停止後の直列性と呼出結果は [inference-lifecycle 検証](inference_lifecycle.md) と [スキル](../../.agents/skills/inference-lifecycle/SKILL.md) を使う。
送信元制限、先生コードの公開条件、役割別の参加失敗回数と参加制限は [school-access 検証](school_access.md) と [スキル](../../.agents/skills/school-access/SKILL.md) を使う。参加制限は既存の ws-teacher-ingress の `--join-limit-check` からも検査できる。

`lesson_recording.py` は実際の `Lesson`、`Pipeline`、`SessionRecorder` に入力を与え、JSONL の発話を授業ごとに比較する。
Python の asyncio とファイル書込を含む実装への忠実さを優先し、別言語への手書きモデル化を避けた。
選んだ道具は Python による有限入力の全列挙であり、SMT による証明や無制限の形式証明ではない。
次回の変更では [lesson-recording スキル](../../.agents/skills/lesson-recording/SKILL.md) を使う。

## 調べる範囲

通常操作の探索では、初期の start と確定発話1件に続き、start、pause、end、確定発話、記録ON、記録OFFの全操作列を長さ4まで与える。
各列の最後に end を実行し、保存済みの発話集合を期待した授業別の集合と比較する。
1,555列を調べる。確定発話は最大5件、記録器の世代は最大3つとなる。
発話の入力境界は `_publish_turn` であり、ASR、文法判定、VAD の網羅を意味しない。
確定発話の操作は live のときにだけ発話を入力する。
最終保存されたファイルのバイト列が後の操作で変わらないことも確認する。
処理待ちの暫定保存は、同じ保存先へ遅着した発話・訳文を補うため更新される。

未完了 ASR の探索は、実際の `feed_audio` と `_asr_worker` を通す。
振幅1000の音声1件を、完了を手動制御できる executor で待機させる。
end より後に restart、その後に次授業の確定発話という順序を固定する。
ASR 完了をこの列の4箇所すべてに置き、restart が start と pause の場合を調べる。
pause で再開する場合は、その直後に start してから次の確定発話を入力する。
合計8順序となる。

未完了の executor ジョブがあるとき、検証器がイベントループの時計を30秒進め、保存完了を待つタイマーを期限切れにする。
呼出側の待機だけを中断し、バックグラウンドの ASR・MT 排出と最終保存は継続させる。
処理中の再開は ended のまま拒否されることを確認し、ASR 完了後に再試行する。
次授業の発話が再開拒否中に位置する順序では、再開成功後にその発話を入力する。
このシナリオでは ASR 上限を90秒に設定する。30秒の 保存待機の期限切れを2回経ても ASR が未完了である順序を表す。
既定の ASR 上限60秒で、60秒以上経っても同じ ASR が完了待ちだという保証には使えない。
実時間での待機、推論の性能、drain の実装の正しさは検証しない。

保存失敗は、再開2種類と障害2箇所の4ケースを実行する。
`SessionRecorder.write` の入口と、作業用 JSONL を書き終えた後の最初の `_write_markdown` の入口で OSError を注入する。
失敗が続く間は ended と未保存の記録器を保持し、障害解除後に両授業の記録を保存できることを確認する。
さらに `--suite publication` は未完了 ASR を暫定保存後に完了させる。確定版の JSONL と日本語 Markdown の各置換直後に OSError を返す2ケースで、両ファイルが暫定版とバイト単位で一致し、終了を再試行すると遅着発話も一度だけ保存されることを確認する。
翻訳ファイル、復元中の障害、再試行中の個別アクセス権は [記録器の回帰試験](../../tests/unit/test_recorder.py) で検査する。プロセスクラッシュは対象外。

ファイルごとの発話をソートして比較するため、欠落、重複、授業間の混在を検出する。
ファイルの並び、発話順、seq、時刻、翻訳、Markdown の内容は保証しない。
生徒は接続しないため MT ジョブは発生しない。simple 戦略を使用する。
同時の control 呼出し、記録トグルと未完了 ASR の交錯、複数の未完了 ASR は対象外。

## 修正前の反例

同期コミット `30c3d455829c7ebb6615383c634d89fe41d87759` の製品コードでは、通常操作1,555列と保存失敗4ケースは成功する。
未完了 ASR の8順序では6順序で `recording_ownership` に違反する。
ASR が end より前に完了する2順序は成功する。
実行結果は [baseline.json](baseline.json) に記録している。

欠落は次の順序で起きる。

1. 授業Aで1件を確定し、次の音声を ASR 処理中にする。
2. end の drain が30秒でタイムアウトし、1件目だけを保存する。
3. ASR が完了し、2件目が保存済みの記録器へ追加される。
4. 再開時の保存は `_written` により何も書かず、記録器を交換する。
5. 2件目は JSONL に残らない。

混入は次の順序で起きる。

1. 授業Aの ASR を未完了のまま end し、drain をタイムアウトさせる。
2. start 時にも drain をタイムアウトさせ、授業Bの記録器へ交換する。
3. 授業Aの ASR が90秒の制限時間内に完了する。
4. `_publish_turn` が現在の記録器へ追加し、授業Bの JSONL に授業Aの文が残る。

タイムアウト時の部分保存自体は既存の仕様である。
この検証では、後から正常に確定した発話にも所属を保つことを要求する。
これらは [issue #115](https://github.com/s-ictokuyama-glitch/LinguaBridge/issues/115) の修正前の反例であり、baseline は比較用に保持する。

## タイムアウト後も元の授業へ保存する

保存待ちが30秒を超えた場合、現時点の内容を暫定保存し、先生に処理中であることを通知する。
待機のタイムアウトを理由に ASR や翻訳の結果を捨てない。
バックグラウンド処理が ASR、末尾の Turn、翻訳の順に排出し、追加操作がなくても同じフォルダへ最終保存する。
次授業への start と pause は、排出と最終保存が完了するまで拒否する。
最終保存に失敗した場合も、記録器と保存先を保持して再開を拒否し、次回の操作で保存を再試行する。
記録OFFで保存対象がないサーバー停止は排出待ちを省略するが、次授業への再開時は必ず排出する。

`Lesson` が記録対象を決め、記録器と確定保存タスクを管理する。
`Pipeline` は確定発話を同じオブジェクトで `Lesson` に渡し、後から訳文を追加する。
サーバー停止時の終了通知と保存は、実際の WebSocket を使う `tests/integration/test_recording.py` で確認する。

この方針では、同時に処理する授業を一つに保つことで遅着音声の所属を守る。
受理した発話の期待値は削らず、再開拒否時には期待モデルの授業世代も進めない。
記録 ON/OFF は既存の確定時判定を維持し、未完了 ASR と記録トグルの交錯は引き続き探索範囲外とする。
ASR 自身の制限時間超過、幻覚除外、過負荷による既存の破棄は、この保存待ちの方針とは別の規則である。

## 検出器を確認する

`--mutation-check` は `server/` の一時コピーに4つの破壊を別々に適用する。
授業を再開するときの記録器交換を削除すると、通常操作で所属の比較が失敗する。
再開前の保存待ちを削除すると、保存失敗中の再開拒否の確認が失敗する。
暫定保存を最終保存として封印すると、未完了 ASR の探索で所属の比較が失敗する。
公開失敗時に `RecordingFiles._restore` を省くと、`provisional_rollback` が変更されたファイルを示す。
それぞれ予想した診断と終了コード1を確認する。元の製品コードは変更しない。
baseline は修正前の2つの破壊検出を含む。
