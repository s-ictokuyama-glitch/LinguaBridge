# 有界検証の同期記録 91dd1bb

[前回の同期](maintenance-5cb0687.md) から製品 `91dd1bb` までの範囲は `git log --format="%h %B" 5cb0687..91dd1bb` で確認できる。433コミットには前回検証の取り込み `fa43b57`、複数の検証変更を含む `863c83d`、音声テストの実行期限変更 `7ed4ada`、画面検査の手順変更 `91dd1bb` が含まれる。下表には検査に関わる主なコミットを示す。

登録34件の変更前と再実行の結果はすべて終了コード0、JSON の `status` は `PASS`。追加の画面検査は変更前に4画面で失敗し、表示仕様への追従後は全画面で通った。検査対象の製品で再現する不具合、実行不能な検査、探索範囲の縮小はなかった。

## 変わった条件と根拠

- 旧画面検査では過去へ戻るたびに50件増え、最後は全件が同時に並ぶと仮定した。最初の移動で期待140件に対し実際は90件だった。`afd69dc` と `0150e5a` の [表示テスト](../../../tests/issue_271_student_ui.cjs) に従い、90件を上限に前後へ50件ずつ移動する。601件なら最新から先頭を経て最新に戻る23区間を照合する。英中とも番号、原文、訳、言語、未訳表示を各区間で比較する。配信の検査だけではこのずれを検出できない。
- [再準備](../../../server/inference_process.py) の成功前に復旧を通知しない条件は `8058fc8` と `3bd73bf` が根拠。音声認識の再準備は発話2、翻訳の再準備は発話1のもう一方の言語が開始する。旧記録ではどちらも発話2としていた。
- 中国語の二つの解答を同じ感動詞に訳すと、答えを入れ替えても同じ字幕になる。`c303332` の [解答例](../../../tests/unit/test_mt_context_glossary.py) と `74beefc` に従い、生成器が同じ訳を返す条件で「うーん」と「まあ」を欄別に引用し、順序を保つか調べる。
- [授業記録](../../../server/lesson.py) は終了前の切替と確定中に初めて求めた閲覧用の訳を区別する。`724f5ab` と `a4d4476` に従い、両方を配信し、前者だけを保存する。追記は `ca27085`、`15aa716`、`118ebda` に従い、途中で切れた行、失敗した追記、次の発話を順に与え、再試行前後を照合する。
- [先生の送信](../../../web/teacher.js) では `5e6f46b` により混雑時も終了確定で残りの音声と指示を順に渡す。一時停止は空きを待つ。[先生の交代](../../../tests/unit/test_lesson.py) では `dc76ac2` により音声確定後の状態を渡す。旧接続の切断待ちが新しい操作を妨げない条件も維持した。
- `456f9f1` の [弱音の対照例](../../../tests/audio_worklet.cjs) に従い、二声の入力を入れ替えて送信音量を確認する。`a528f44` の [遅延テスト](../../../tests/unit/test_latency_metrics.py) に従い、前半の待ち時間に後半の音声長を加え、後半には二重に加えない。`d8596f4` と [参加案内のテスト](../../../tests/integration/test_ops.py) に従い、コードを見せない別端末にも公開先の生徒用 URL が届くかを調べる。

マイクの追加検査を作成中に、短くしたパケットを通常の長さで読んで例外になった。検証側で長さを先に照合し、短いパケットを `packet_bytes` 違反として扱った。例外は検出成功に数えていない。

## 検査別の結果

「更新」は今回検査内容を変更したもの。「整合」は対象期間中に検査も追従済みか、変更が検査対象の性質に影響しないもの。各行は [レジストリ](../../../scripts/formal/run.py) の `--name` に対応する。[実行手順](SKILL.md) と各基準 JSON に上限、条件、破壊検査の結果を記録した。破壊は一時コピーに限る。

| 検査 | 判定・関連コミット | 照合した範囲 | 検出した破壊例 |
| --- | --- | --- | --- |
| asr-backlog | 整合 c4240be | 深さ4。統計項目を追加後も処理中を含む容量と順序を維持 | `ignore_active` |
| asr-overload-recovery | 整合 1083f87 | 129条件。実モデル用の公開先を分離し、過負荷後の再受理を照合 | `never_readmit` |
| caption-recovery | 整合 046c7c9・2beb650・eec1e87 | 1,562列と再開10,368列。言語別の再送開始位置と時限の区切り。選択対象に通信定義を追加 | `duplicate_caption` |
| classroom-language-demand | 整合 77c0683・84764e4・0dba62e | 294条件。途中参加と再送0～2件での直前2件の文脈を照合 | `drop_context` |
| client-delivery | 整合 e1ae825・c16c5ca | 深さ4。先生向け任意通知の間引きと必須通知の順序 | `wrong_encoded_text` |
| continuous-speech | 整合 b4a8029 | 162条件と模擬3,000秒。分割をまたぐ音声と字幕 | `drop_carry` |
| haas-decode | 整合 90c171a | 符号化後0～2フレーム。用語指定なしの貪欲復号の進行 | `blank_does_not_advance` |
| hymt-translation | 更新 74beefc | 通常128条件と解答順を変えた64条件。失敗後の英中配信と再送 | `merge_answers` |
| idle-inference-recovery | 整合 bf7a845・1083f87 | 待機中の子プロセス終了16条件。次の要求後の英中配信 | `no_asr_replacement` |
| inference-lifecycle | 整合 3bd73bf | 深さ5、最大2要求。実行の直列化、中断、停止 | `parallel_workers` |
| inference-startup | 更新 3bd73bf・20f7dd9 | 暗黙60列、明示2列、復旧8条件。字幕と先生の通知順 | `ready_after_failure` |
| lesson-audio-boundary | 整合 4fe446b・1083f87 | 256条件。終了と一時停止で時刻の起点と旧音声の残留を照合 | `drop_flushed_audio` |
| lesson-endurance | 整合 799343f | 期限6条件、模擬3,000秒の8条件、実プロセス4条件。翻訳開始の通知位置に追従済み | `double_deadline` |
| lesson-liveness | 更新 afd69dc | 深さ6、英中各601件の前後移動、実音声32回の字幕と表示 | `lose_older_page`、`lose_newer_page` |
| lesson-recording | 更新 22e37b9・724f5ab・15aa716 | 1,555操作列、終了38条件、追記4条件。閲覧訳の除外、未完の行と再試行 | `record_view_only_translation`、`forget_failed_append`、`merge_fragment_with_retry` |
| live-audio-gap | 整合 1083f87 | 384条件。途切れの前後の音声と字幕を対応付ける | `forget_audio` |
| microphone-sample-rates | 更新 d7a8dcc・456f9f1 | 2,100条件に3レートで二声の順序を変えた6条件を追加。各100ミリ秒の実効値と模擬3,000秒の送出 | `omit_blend_gain` |
| morph-lesson | 整合 a528f44 | 深さ4。形態素による発話境界と配信の継続。遅延は turn-assembly で照合 | `lose_boundary` |
| morph-silence | 整合 8d3143d・b78a0f1 | 74条件。短音の棄却後も無音で確定するか照合 | `forget_pending_boundary` |
| school-access | 更新 d8596f4・de38831 | 参加制限は深さ8。コード開示の条件と生徒用 URL を区別。証明書生成の依存先を追加 | `missing_student_url` |
| silero-lesson | 整合 390a628 | 深さ3と実ONNX推論。標準設定で継続しきい値を照合 | `native_normalization` |
| slow-student-continuity | 整合 e1ae825 | 深さ4、遅い接続が他の生徒に及ぼす影響 | `await_each_socket` |
| student-continuity | 整合 77c0683 | 深さ4、再送とライブ配信の順序 | `replay_before_live` |
| teacher-audio | 更新 5e6f46b・a418600 | 合法24列、回線回復48条件と停止6条件。音声と指示の順序 | `defer_end` |
| teacher-audio-resume | 整合 5e6f46b | 608条件。収音再開後の字幕を照合。送信待ちは teacher-audio で確認 | `send_while_stopped` |
| teacher-continuity | 整合 4fe446b | 深さ4。交代と切断時の音声確定、手動停止の保持 | `lose_disconnect_flush` |
| teacher-lifecycle | 更新 dc76ac2・4e26ce9 | 深さ4と音声確定中の交代2列。交代済みの先生の再接続も区別 | `join_before_flush` |
| teacher-microphone | 整合 8115051 | 合法9,724列。機器切替中の一時停止、切断、古い取得結果 | `stale_result_attaches` |
| teacher-page-rejoin | 整合 4e26ce9・1083f87 | 10条件と実モデルで授業中、一時停止中の再読み込み | `lost_third_card` |
| teacher-recording-retry | 整合 5cac644・07c97f0 | 通知到達と消失の各80件。保存先と再試行。選択対象に字幕配信を追加 | `disable_retry` |
| translation-backpressure | 整合 799343f | 325条件。翻訳の混雑と通知、後続字幕の復帰 | `lose_resumed_chinese` |
| turn-assembly | 更新 a528f44 | 深さ4と11.5、12、12.5秒の早期分割。前後の待ち時間 | `omit_remainder_wait` |
| vad-segmentation | 整合 190c5e3・e4c1d60・b4a8029・67de513 | 語頭、連続無音、強制分割後の無声部分と再開を照合 | `ignore_continuation` |
| ws-teacher-ingress | 整合 4e26ce9 | 先生権限の判定と深さ8の参加失敗回数。再参加識別子は teacher-lifecycle で確認 | `student_audio`、`failure_not_counted` |

## 残る範囲

操作列、音源、言語、ブラウザーは有限。任意の並行実行、機器固有の音声特性、学校のネットワーク、媒体の電源断や全権限の組合せは対象外。用語付きの認識、反復除去、任意の設問表記、翻訳品質、終了後の再起動から再度アイドル解放するまでの全順序も網羅しない。実機の性能とリプレイの合否は別に測る。
