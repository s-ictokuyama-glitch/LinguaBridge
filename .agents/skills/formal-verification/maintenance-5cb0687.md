# 有界検証の同期記録

`e98a3f9..5cb0687` の15コミットを確認した。登録34件は変更前と変更後にすべて終了コード0、JSON の `status` は `PASS`。下表の「更新」は検査本体、実モデル用の補助検査または実行条件を直したもの。「整合」は現行の性質と手順を維持したもの。対象ファイルの選択と同期点はどちらも更新した。製品の不具合を示す反例、実行不能な登録検査、探索範囲の縮小はなかった。

各行は [レジストリ](../../../scripts/formal/run.py) の `--name` で選択できる。再実行と追加検査の手順は [SKILL.md](SKILL.md) を参照。破壊例は一時的に欠陥を入れて検出したもの。件数、反例、実行条件はレジストリの各基準 JSON に記録した。表には特に関係するコミットを示す。共通して、前回同期 `dd35dad`、既存検査も一部追従済みの `9809b4c`、手順の変更 `5cb0687` を確認した。

## 変更前に見つかったずれ

- 旧画面検査は受信直後に全字幕が DOM に並ぶと仮定し、12画面で失敗した。現在は次の描画を待ち、最新90件と、過去へ50件ずつ展開した全件を照合する。根拠は [表示仕様のテスト](../../../tests/issue_271_student_ui.cjs) と [生徒画面](../../../web/student.js)。先生再参加の実モデル検査で一時停止中の再読込後に3枚目が欠けたのも描画前の観測だった。描画後でも欠ければ失敗する。
- 旧検査は字幕の言語を常に翻訳先とみなした。翻訳失敗時は日本語原文と未翻訳の表示を求める。[復旧テスト](../../../tests/unit/test_issue_267_recovery.py) と生徒画面が根拠。通常の実翻訳では原文への代替を許さない。
- 音声認識の待ち上限は30秒から60秒になった。[設定](../../../config.yaml) に合わせ、最初の処理を保留して処理中の音声も数える。4秒の音声を24件投入し、15件受理、9件破棄、後続の英中字幕の復帰を確認した。終了後の時刻はゼロ起点、一時停止後は続きからという区別も加えた。
- 無音試験の差し替え先は別スレッドに渡す判定関数に移った。翻訳の観測は原文・言語の2引数から文脈を含む3引数に移った。旧手順の例外や時間切れは検出成功に数えていない。実モデルでの言語別配信、過負荷、無音、音声の途切れを再実行した。

## 検査別の結果

| 検査 | 判定・関連コミット | 確認した範囲と変更理由 | 検出した破壊例 |
| --- | --- | --- | --- |
| asr-backlog | 整合 277a163 | 深さ4、処理中を含む容量と順序。上限は引数で与える | `ignore_active` |
| asr-overload-recovery | 更新 277a163 | 129条件。実モデルでも新しい容量を確実に超え、再受理まで確認 | `never_readmit` |
| caption-recovery | 整合 276fb1f | 1,562列と参加・復元例。言語変更と再送の重複を照合 | `duplicate_caption` |
| classroom-language-demand | 更新 5a56a80・a3de934 | 291条件。英中仏6発話の先頭言語の交代と、直前最大2件の文脈を追加 | `fixed_language_order`、`drop_context` |
| client-delivery | 更新 276fb1f | 深さ4。共通の符号化済み字幕を3接続に配り、文字列と復号結果を照合 | `wrong_encoded_text` |
| continuous-speech | 整合 277a163・dc29522 | 162条件と3,000秒の模擬入力。分割後の音声保存と翻訳継続 | `drop_carry` |
| haas-decode | 整合 a0f2dcb | 符号化後0～2フレームの進行と出力。用語認識の精度は対象外 | `blank_does_not_advance` |
| hymt-translation | 整合 5a56a80 | 128条件で言語・失敗時のキャッシュ・確定番号を照合。訳質は対象外 | `cache_error` |
| idle-inference-recovery | 更新 0c2d76b・a3de934 | 16条件。実翻訳呼出しの文脈引数に対応し、待機中の子の終了後に字幕を照合 | `no_asr_replacement` |
| inference-lifecycle | 整合 0c2d76b | 深さ5、最大2要求で直列化・中断・停止を照合 | `parallel_workers` |
| inference-startup | 整合 0c2d76b・a3de934 | 60列と実プロセス8条件。再準備の猶予を手順に明記 | `charge_recovery_to_request` |
| lesson-audio-boundary | 更新 0c2d76b | 256条件。終了と一時停止の時刻を分け、実翻訳と旧音声の不在を照合 | `drop_flushed_audio` |
| lesson-endurance | 整合 277a163・0c2d76b | 期限6条件、模擬3,000秒を8条件、実プロセス4条件 | `double_deadline` |
| lesson-liveness | 更新 0c2d76b・276fb1f | 深さ6。英中各601件の段階表示と原文表示、実音声32回の翻訳を照合 | `stop_asr_after_16`、`lose_older_page` |
| lesson-recording | 更新 c9eca8b | 1,555操作列に加え、追記前後の遅延翻訳、UTF-8末尾の途切れと再集約を確認 | `lose_late_translation` |
| live-audio-gap | 更新 5a56a80 | 384条件。実翻訳で文脈を受け取っても元の発話と字幕を対応付ける | `forget_audio` |
| microphone-sample-rates | 整合 a13183b | 200条件と模擬3,000秒で標本数と送出単位を照合 | `round_ratio` |
| morph-lesson | 整合 dc29522 | 深さ4、合法1,548列。発話境界と配信の継続 | `lose_boundary` |
| morph-silence | 更新 277a163・dc29522 | 74条件。実音声の判定を実行先で観測し、無音での確定を照合 | `forget_pending_boundary` |
| school-access | 整合 03c176a | 参加経路・証明書・設定の検査と30破壊。学校の実ネットワークは対象外 | `source_guard_removed` |
| silero-lesson | 更新 277a163・9809b4c | 深さ3と実ONNX推論。独立したSilero実行環境から任意のWhisper依存を外した | `native_normalization` |
| slow-student-continuity | 整合 276fb1f | 深さ4、合法180列。遅い接続による他の生徒への影響 | `await_each_socket` |
| student-continuity | 整合 276fb1f | 深さ4、合法1,108列。再送とライブ配信の順序 | `replay_before_live` |
| teacher-audio | 整合 a13183b | 収音の合法24列とブラウザー実行。物理マイクの特性は対象外 | `initial_context_never_resumed` |
| teacher-audio-resume | 更新 a13183b・0c2d76b | 608条件。実音声の再開後に英中とも翻訳済みであることを確認 | `send_while_stopped` |
| teacher-continuity | 整合 89603d0 | 深さ4、合法210列。交代・切断時の処理と手動停止の保持 | `lose_disconnect_flush` |
| teacher-lifecycle | 更新 89603d0 | 深さ4。旧接続の終了を待たず新しい先生が操作できる順序を追加 | `block_on_replaced_teacher` |
| teacher-microphone | 整合 a13183b | 合法9,428列。古い取得結果が選択中の機器を奪わない | `stale_result_attaches` |
| teacher-page-rejoin | 更新 89603d0・276fb1f | 10条件と実モデルの授業中・一時停止中。描画完了後に3枚目を照合 | `lost_third_card` |
| teacher-recording-retry | 整合 c9eca8b・01f60c2 | 通知到達80件と消失80件。記録失敗後の再試行 | `disable_retry` |
| translation-backpressure | 更新 5a56a80 | 325条件。文脈付き実翻訳の保留、破棄通知、後続の中国語字幕まで照合 | `lose_resumed_chinese` |
| turn-assembly | 更新 277a163・dc29522 | 深さ4。強制分割を加え、文末での早期確定を11.5、12、12.5秒で確認 | `ignore_forced`、`lose_remainder` |
| vad-segmentation | 更新 277a163 | 133,340条件。開始0.5・継続0.35の境界を含む1,024列と無音部分の引き渡しを追加 | `ignore_continuation`、`discard_handoff` |
| ws-teacher-ingress | 整合 89603d0・03c176a | 260条件、参加制限は深さ8。権限と失敗回数の計上 | `student_audio`、`failure_not_counted` |

## 残る範囲

有界な操作列と固定音声の観測であり、任意の並行実行や実時間の性能を保証しない。3言語は制御した実行で、実モデルの配信は英中で確認した。用語辞書・フィラー処理を含む翻訳品質、任意のGPU構成や代替エンジン、実機の抜き差し、exFAT媒体の電源断は網羅していない。性能測定とリプレイは別の記録として維持した。
