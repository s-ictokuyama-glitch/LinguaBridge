# 2026年12月2日のコードベース監査

基点は `localServer2` の `fa36641`。先生のマイクから生徒の字幕・授業記録までをたどると、故障が残っていたのは無音期限の重なり、接続の交代、保存のやり直しなど、状態が切り替わる瞬間だった。実装の境界を保ったまま反例を回帰試験に加え、認識評価の採点時間を約93%短縮した。授業記録の保存途中の障害は未解決。[設計と公開操作](../architecture.md)

## 調査範囲

`git ls-tree -r fa36641` の566ファイルを棚卸しした。製品はサーバー49ファイル（Python 48モジュールと用語辞書）と Web 14ファイル。開発側は通常のスクリプト40、形式検証113、通常テスト106、追加QA16。ほかに文書91、スキル50、CI 1、ルートの設定・起動・依存宣言等15、生成済み構造グラフ71がある。

Python は追跡対象を構文解析し、関数・クラス、依存、検証の入口を調べた。製品・検証器は音声、授業・配信、計測・QA、設定・起動・配布の順に責務と利用箇所を突き合わせた。既存の構造グラフには旧 `Session` への参照が残っていたため、現在の `Lesson`・`Roster` の責務はソースと依存検査で確認した。既存の受け入れ結果は取得時点の記録として参照した。

生成グラフ71件、第三者製のQRライブラリとフォント、PNG・XLSXの内部はコード精査から除いた。モデルの重み、第三者パッケージ、Git管理外の過去の一時領域は変更対象外。監査範囲はファイル単位で集計した。テストは機能と障害別に突き合わせた。

## 維持する設計

- `Lesson` が授業状態と記録の切替を所有し、`CaptionHistory` が通し番号を所有する。誰の発話か、いつから復元できるかを配信経路ごとに決め直さずに済む。
- `AsrBacklog` は音声量、`Roster` は接続ごとの送信容量を管理する。遅い端末、推論停止、履歴の再送という別々の故障を独立に注入して検査できる。
- 設定を読む入口、エンジンの生成、2層の配布設定を既存の実装に保った。先生コードの公開条件や記録の既定OFFは、それぞれの境界にすでに回帰試験がある。
- 新しく設計する場合も、授業状態は `Lesson`、接続の所有権は接続単位、翻訳の需要は言語単位に置く。今回の二重参加は、生徒画面にも「操作できるのは現在の接続だけ」という既存の規則を適用して解消した。計測では同じ標本を扱う2経路を共通化し、保存では同じ内容でもファイル個別の権限が異なることを採用条件に加えた。
- 有界探索は実装を駆動し、意図的に壊した実装も検出できるかを調べる。無限長の入力、OSやネットワークの全状態に対する形式証明は実施していない。

## 改善計画と実験

各行の修正は同じ基点から単独で適用・検証できる。共通のQAファイルに触れる変更は、最後に組み合わせて再検査した。

| 改善・優先度・PR | 対象・根本原因 | 採用条件と観測 | 変更リスク |
| --- | --- | --- | --- |
| VAD・高 [#245](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/245) | `VoiceSegmenter._process_frame` は、発話を閉じたフレームで文の無音期限を判定しなかった。設定値が異なっても切り上げ後に一致する。 | 500/512 ms の設定で、実 Silero・Haas・Hy-MT2 が次の発話前に先生・英・中それぞれ0→1件、次の発話後は各2件。既定設定の60秒のPCMから得た324イベントは同一。 | 時刻境界。等値・同じ枠への切り上げ・異なる枠、受信順序を比較。 |
| SEND・高 [#246](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/246) | `ClientSender._kill/aclose` は、切断応答を無期限で待ち、排出中に生まれた切断タスクを取り逃す場合があった。 | 失敗・満杯・排出中に止まる接続を回収。1,211の合法操作列、10種類の変異、50分仮想授業で英中各600字幕を確認。 | キャンセルに応じるソケットが前提。OSの全切断経路は対象外。 |
| SAVE・高、製品の変更は保留 [#250](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/250) | `SessionRecorder.write` が暫定保存済みのJSONLを直接開き直し、途中で書けなくなると前回の内容も失った。 | ディスク容量不足相当の注入で141バイト→0バイト。同じプロセス内で再試行すると2行を回復した。置換の試作は旧バイトを保ったが、既存ファイルに付けた固有のアクセス権を失ったため不採用。 | 次案では書込中・公開後のアクセス権と、失敗直後にも前回の完成ファイルを回収できることを両方確認する。 |
| JOIN・高 [#247](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/247) | `web/student.js` に参加中のソケットの所有者確認がなく、連打で複数の参加が成立し、古い close が再接続を増やした。 | 実Edgeの同一イベント内の連打、誤コード後の再参加、古い応答・切断を再現。修正前は失敗、修正後は参加・復元・授業再開の7シナリオすべて成功。 | 参加画面と再接続。バックオフ、言語、受信済み字幕番号を照合。 |
| METRIC・高 [#244](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/244) | `scripts/acceptance.py` は判定前に丸め、`scale_bench.summarize` は偶数個の標本で中央の上側だけを使った。 | 8,001 ms、中央値5,000.5 ms、メモリ上限＋1バイトを正しく不合格にした。791通りでスケール・リプレイ統計が一致。保存済み受け入れ5レポートの再監査と旧スケール16点の表示が一致。 | 新しいレポートの数値は細かくなる。過去に丸めた標本は復元できない。 |
| RUN・中 [#248](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/248) | `InferenceRunner.run` は正の期限があるとモデル自身の `TimeoutError` を呼出期限の超過として返した。 | 内部例外、実期限、期限ゼロ、同一イベントループ周回の競合を区別。実行可能な1,850列、実スレッド4ケース、変異6種を確認。 | 注入エンジンのスレッド実装。実プロセスの既存契約に合わせた。 |
| SCORE・中 [#243](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/243) | `text_metrics.edit_counts` は各セルに内訳オブジェクトを生成し、距離と同点順を繰り返し計算していた。 | 2行の作業領域に距離・削除・挿入を持ち、末尾の一致を先に除く。長さ0〜6の2値列16,129組で全内訳が基点と一致し、実入力の下書き全文も一致。 | 選ばれる編集経路。同点の置換優先と共通の語尾を継続テストに追加。 |
| QA・中 [#249](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/249) | ブラウザー試験の2生成側と台帳が、検査に含めるファイルの規則を別々に持っていた。 | 3か所を `qa_evidence_manifest.reviewed_tree_files` へ統合。4ファイルで26行追加・67行削除、関連242件成功。 | 証拠の対象漏れ。起動前の検証、検査対象の種類、過去の証拠形式を保持。 |
| 生徒の記録表示・中 [#251](https://github.com/s-ictokuyama-glitch/LinguaBridge/pull/251) | `web/index.html` の記録表示だけが日本語固定で、既存の言語切替の辞書に接続されていなかった。 | Edge の STU-07 で英語画面に日本語が残ることを再現。辞書に接続して英→中→日→英の切替、記録中の途中参加と停止後の非表示が成功。 | 生徒向け表示。日本語への切替は試験用の言語設定で確認した。 |

## 統合結果

9件を `localServer2` へ squash マージした。マージ後の `2720a7d` と9件を組み合わせて検証したツリーの差分は全ファイルで0件。WebSocketのメッセージ、設定キー、授業記録の形式、既存レポートのキーを維持した。

基点からの変更は29ファイル、341行追加・165行削除（監査報告を除く）。内訳は製品が41行追加・17行削除、開発ツールが84行追加・113行削除、テスト・有界検証が209行追加・24行削除、検証手順が7行追加・11行削除。外部依存の追加・削除は0件。公開する検証結果は集計に限り、授業音声、書き起こし、通信トレースは含めていない。

### 何を実行したか

| 入口 | 結果と条件 |
| --- | --- |
| `python -m pytest tests -q -ra` | 1,653件とサブテスト3件が成功。スキップ9件は任意のモデル・実行ファイル4件とWindowsのリンク作成権限5件。期待失敗4件は代替翻訳モデルの品質3件と暫定記録1件。Windows標準PowerShellモジュールを検索パスに含め、検証用送出音声を与えて実行した。 |
| `python -m pytest qa_checks -q -ra` | 334件成功、10件スキップ。内訳はWindowsのリンク作成権限9件と物理マイク1件。 |
| 型・依存規約 | `mypy server` は48ファイルでエラー0件。アーキテクチャ試験3件が成功。9件のPRでGitHubの `server-imports` が成功した。 |
| 実装の有界検証 | VADの入力129,768件、morphによる英中字幕の比較72件で変異6＋4種を検出。送信の合法操作列1,211件・変異10種、遅い生徒のいる50分仮想授業で英中各600件・変異13種を確認。推論の合法操作列1,850件・実スレッド4ケースで変異6種を検出した。各検査の `--mutation-check` と入力の上限は[検証手順](../../scripts/formal/README.md)にある。 |
| 実Edgeの画面試験 | 最後の表示修正前に46件中 STU-07 のみ失敗。修正後、`scripts/qa_browser.py` が46件すべて成功。実サーバーを使う `scripts/qa_native_browser.py` の REC-02、STU-06、CONN-02 も計4シナリオ成功。辞書3言語の切替は実WebSocketでも確認した。 |
| 音声入力から保存まで | 開発版の製品CLIを起動し、Edgeの先生1人・生徒2人を接続。検証用WAVをマイク入力に使ってAudioWorkletから1,366,400バイトを送出し、実Silero・Haas・Hy-MT2を経て原文・英語・中国語の字幕が各3件届いた。うち記録ONの2番目の発話だけを保存。表示設定の再読み込み後の保持、ページ例外0件、検証用7プロセスの終了も確認した。[再現手順](../../.agents/skills/verify/SKILL.md) |

開発版の音声試験と通常テストを行い、最後に入れた変更は記録中の文言とその画面試験である。配布は既定構成のビルド計画でモデル入力1,796,967,011バイトを確認した。今回の変更から新しいZIPを生成して新規端末に展開する試験、学校LAN、実マイク、管理者権限の初回設定、実時間の45分授業は未実施。[現地受け入れ #151](https://github.com/s-ictokuyama-glitch/LinguaBridge/issues/151)

## 性能の比較

開発機の Windows、Python 3.12.10 で、同じ入力をメモリに読み込んで各処理を3回計測した。ミリ秒、表内は実行順。各発話の正規化・採点、候補選択から下書き全文の生成までを含む。

| 処理 | 変更前 | 変更後 | 中央値の比 |
| --- | --- | --- | --- |
| 保存済み29発話のCER・句読点込みCER・WER | 75.81 / 74.83 / 75.33 | 5.14 / 5.13 / 5.26 | 14.7倍 |
| 授業音声6候補・50区間の正解文下書き | 6,814 / 7,128 / 6,973 | 789 / 803 / 836 | 8.7倍 |

前者は `docs/bench/2026-08-23-baseline.json` の `results["asr-ext:small"]["items"]` を読み、各組の `ref` と `hyp` に `cer_counts` を句読点の除去あり・なしで1回ずつ、`wer_counts` を1回適用する。後者は評価に保存した6件の `*-plain.candidate.json` をファイル名順に読み、候補の名前を `-plain` の前までとして `CandidateRun` の辞書を `render_draft` に渡す。採点の全内訳と下書き全文の SHA-256 は前後でそれぞれ一致した。教材の書き起こし自体は評価ディレクトリに保持する。

既定のVADでは60秒の音声を100 msずつ入力し、各7回の処理時間の中央値が174.20→176.62 ms、範囲が171.86–181.01→171.20–180.70 msだった。授業の認識・翻訳は別途、3.45秒の検証音声を事前準備後に5回実行した。ASRの中央値104.38 msのうち特徴抽出は2.50 ms。実モデルの英訳は408.68 ms、中訳は404.82 msで、翻訳キャッシュを使わない測定。今回、教室に届く字幕全体が高速化したと判定できる測定結果はない。

## 現時点で採用しない変更

- Python の10行以上の関数を構文木から抜き出し、docstring を除く本体の完全一致を調べた。基点の製品サーバーに該当する重複は0組。検証器・ツール側には15組あり、通常のファイル列挙を統合した。起動時に他のコードを読む前に行う検査は順序に意味があるため維持した。[依存規約](../adr/0004-server-import-boundaries.md)
- 列挙規則を統合した4ファイルでは、`if`・条件式・ループ・例外節・内包表記・match節を構文木で数えた件数が1,126→1,117。採点処理のモジュールは189→182行、同じ数え方で14→15箇所。共通の語尾を先に読み飛ばすループが増えた。いずれもPythonの構文上の個数で、人が読む難しさの尺度とはしていない。
- 45分リプレイの音声準備では、試作で読み取り394回を10回へ、準備時間0.127秒を0.025秒へ短縮できた。45分につき約0.1秒のため、読み出し・配列確保の別経路を増やす変更は保留とした。
- 推論の前処理置換、既定モデルやキュー水位の変更は、学校用機材・教材での効果と品質維持を検証できる時点で再評価する。モデルごとの入出力の違いに対応する依存も維持した。

## 過去の不具合と現在の検証資産

対象は `localServer2` の `fa36641` から到達できる184コミットと、2026年12月2日に GitHub CLI で取得できた Issue 133件（open 19件、closed 114件）。コミットの件名、本文、変更ファイルを照合し、複数の不具合をまとめた初期レビューと squash コミットは修正内容を分解した。同じ修正が複数の PR 本文に再掲された場合には、最初の対応箇所へまとめた。Issue 番号と PR 番号を区別した。

この表の「有界」は、実装を決められた入力長・状態・スケジュールで実行する検証を指す。「回帰」は決定的な具体例、「実機」は記録された Windows、Edge または指定モデルの実行を指す。検証資産への対応を確認した日と各試験の実行日は別である。今回の履歴調査では、すべての旧コミットや実機試験を再実行していない。

| 修正の系統 | 代表コミット・Issue | 保つべき性質 | 現在の検証資産と限界 |
| --- | --- | --- | --- |
| 授業の所有者と再参加 | `992b2e2`、`f4d6645`、`5e97453`、`e0eee67`、`fca51f7`。Issue #123 | 新しい先生が優先される。古い参加応答、保存待ち完了、旧タブの自動再接続で新しい操作を覆さない。同一接続の再参加でも送信順を保つ。 | `scripts/formal/teacher_lifecycle.py`、`scripts/formal/teacher_continuity.py`、`tests/unit/test_roster.py`、`scripts/qa_native_browser.py`。同じ接続で先生から生徒に役割を変える場合の仕様は #123 に残る。 |
| 参加制限とオフライン動作 | `992b2e2`、`c4174ae`、`2b7f7af`、`fca51f7`。Issue #23、#147～149 | 公開する参加案内は接続元と役割に従う。授業の操作は現在の先生に限り、LAN のアドレス決定で外部接続を使わない。 | `scripts/formal/school_access.py`、`scripts/formal/ws_teacher_ingress.py`、`tests/invariants/test_offline_invariants.py`、`tests/integration/test_ops.py`。学校の接続構成は #151 の現地受入が別途必要。 |
| 字幕の復元、言語切替、公平性 | `b9f98ab`、`678da29`、`967893f`、`8c6228b`、`5441140`。Issue #13、#130、#131、#238 | 最後に**連続して**受け取った番号から復元し、ライブ先着でも中間の欠けを回収できる。言語を戻したときも最新の要求に従う。混雑が解消すれば複数生徒の復元は進む。 | `scripts/formal/caption_recovery.py`、`scripts/formal/student_continuity.py`、`tests/integration/test_caption_backpressure.py`、`tests/integration/test_caption_language_switch.py`、`qa_checks/test_replay_large_gap.py`。履歴の外にある字幕は保証対象外。 |
| 送信・推論キューの過負荷 | `b9f98ab`、`ed0b34e`、`f4d6645`。Issue #25 | ASR は秒数上限内で受理し、満杯時の破棄を観測できる。遅い生徒に引きずられず正常な生徒への配信を続け、空きが戻れば翻訳が再開する。 | `scripts/formal/asr_backlog.py`、`scripts/formal/client_delivery.py`、`scripts/formal/slow_student_continuity.py`、`scripts/formal/translation_backpressure.py`。送信失敗・待ち時間を有限操作とモデル接続で網羅する範囲に限る。 |
| マイクの取得、再参加、状態境界 | `036f53d`、`0710fa3`、`db2a1bd`、`32f740a`。Issue #92、#189、#215、#221 | 入力ブロックの切れ目でサンプル数を増やさず、休止・交代・再参加後の新しい PCM に前回の端数や遅着パケットが混ざらない。復帰後は英中字幕が届く。 | `tests/unit/test_audio_worklet.py`、`scripts/formal/microphone_sample_rates.py`、`scripts/formal/teacher_audio_resume.py`、`scripts/formal/teacher_page_rejoin.py`。物理マイクや全ブラウザーの中断挙動は個別確認。 |
| VAD、文末、強制分割 | `64b215a`、`165aafd`、`8092bd1`、`c82788d`、`d595f37`、`009ce93`、`b17e674`。Issue #34、#202、#211、#218 | 無音閾値はフレーム上限側に丸める。強制分割や flush で受理済み PCM を失わず、停止前の端数は次授業へ越えない。短い有音を挟んだ長無音は文末を確定できる。 | `tests/unit/test_vad.py`、`tests/unit/test_turn_boundary.py`、`scripts/formal/vad_segmentation.py`、`scripts/formal/lesson_audio_boundary.py`、`scripts/formal/morph_silence.py`。異なる確定条件が同一フレームで成立する全組合せの網羅性は未証明。 |
| 音声途絶・統計表示 | `18d8705`、`1cc20b3`、`dfb0bda`。Issue #15、#54 | 無音警告と発話中表示は次の入力で復帰する。配信停止で遅延窓を初期化し、復元字幕をライブ遅延に加えない。 | `scripts/formal/live_audio_gap.py`、`tests/unit/test_stats_breakdown.py`、`tests/integration/test_monitoring.py`。採音の物理故障は仮想時間で再現した入力途絶とは別。 |
| 音声認識の脱落・モデルの品質 | `165aafd`、`9c17dc9`、`97a8b71`、`9750338`。Issue #11、#89、#159、#171 | 無音・幻覚を下流に送らず、長い発話の先頭を扱い、同じ入力・区間・評価条件で候補を比較する。 | `tests/unit/test_hallucination_filter.py`、`tests/unit/test_sherpa_engine.py`、`tests/integration/test_asr_classroom_opening.py`、`scripts/formal/haas_decode.py`、`tests/unit/test_asr_adoption.py`。語義・遅延に関する #89 と #171 は実授業音声、モデル、ホストに依存する。 |
| 翻訳失敗・キャッシュ・言語別配信 | `165aafd`、`12e6ec5`、`11deec4`。Issue #12、#53、#207 | 確定原文を接続中の言語ごとに翻訳し、空訳・例外を成功として配信またはキャッシュしない。同じ文の再試行は成功できる。 | `tests/invariants/test_pipeline_invariants.py`、`tests/unit/test_mt_engines.py`、`scripts/formal/hymt_translation.py`、`scripts/formal/classroom_language_demand.py`。NLLB の実文の意味品質には既知の期待失敗を `tests/integration/test_nllb_quality.py` に残している。 |
| 推論のハング、再準備、待機中の終了 | `1f5bc91`、`4bdd9b2`、`0037261`。Issue #180、#183、#228 | 呼出しの直列性と期限を守り、ハングした推論を終了・回収して後続発話を処理する。待機中に子が終了しても次の字幕を失わない。 | `scripts/formal/inference_lifecycle.py`、`scripts/formal/inference_startup.py`、`scripts/formal/idle_inference_recovery.py`、`tests/unit/test_inference_process.py`。#228 は取得時 open、対応コミットは基点に含まれる。 |
| 記録の所属・時刻・再試行 | `4364cb9`、`3d33d44`、`036f53d`、`ac1d5b1`、`49c08ad`、`4efcb9f`、`1840857`。Issue #91、#115、#129、#194 | 記録は最初の記録発話の時刻と元授業に所属する。保存途中の失敗、同一分の別授業、再接続をまたいでも次の授業のファイルを上書きせず、終了操作で再試行できる。記録無効時は書き出さない。 | `tests/unit/test_recorder.py`、`tests/invariants/test_privacy_invariants.py`、`scripts/formal/lesson_recording.py`、`scripts/formal/teacher_recording_retry.py`。電源断からのディスク全体の耐久性までの証明はない。 |
| 生徒・先生画面と QR | `46f9acf`、`1cc20b3`、`234b810`、`8b6a1f9`、`fa95a63`、`8534c40`。Issue #55、#96 | 参加後にフォームが閉じ、保存領域を使えない端末でも操作できる。狭幅で長文が収まり、上への履歴挿入時に読んでいたカードの位置を保つ。公開先は QR を復号して照合できる。 | `scripts/qa_browser.py`、`scripts/qa_native_browser.py`、`tests/unit/test_qr_decoder.py`。#96 の一部は QA で使うデコーダーの改善。実画面の自動試験は主に Edge。 |
| 接続先の選択・診断・証明書 | `c4174ae`、`fa9fa9b`、`d0e9182`、`22db0b6`、`5d80ac6`、`50fa025`、`89ea5be`、`fa36641`。Issue #36、#38、#40、#100 | 公開URL・QR・案内は現在のアダプターと実効設定を反映し、同じ Wi-Fi を変更と誤認しない。OS診断が途中終了しても収集済み出力を表示する。 | `tests/integration/test_network_advertising.py`、`tests/integration/test_certificate_workflow.py`、`qa_checks/test_ops_network_contracts.py`、`qa_checks/test_remaining_ops_contracts.py`。学校の管理ポリシー、実端末での証明書信頼は #151。 |
| リスナーの停止と準備完了 | `5d24ea4`、`e6390de`、`43109ef`、`752fbba`、`704c6e3`、`fa36641`。Issue #42、#50 | 1接続のリセット後も新規接続を受け、終了要求で両リスナーを回収する。準備失敗中に成功を通知せず、TLS 接続にも停止期限が及ぶ。 | `tests/integration/test_accept_reset.py`、`tests/integration/test_serving.py`、`tests/integration/test_shutdown_after_reset.py`、`tests/integration/test_ops.py`。実ネットワークの全例外順序は未証明。 |
| 配布・初回設定・起動案内 | `8d220cc`、`6673392`、`1f9607c`、`53db078`、`c39c859`、`fa36641`。Issue #16、#51、#52、#106 | 失敗した初回設定は完了扱いにならず再試行できる。配布時は同梱 Python を使い、検査子の終了を待って後始末する。CPU 依存の実装を選び、利用者向けエラーを契約に合わせる。 | `tests/integration/test_first_run.py`、`tests/integration/test_launcher_mode.py`、`tests/unit/test_build_package.py`、`qa_checks/test_windows_launcher_contracts.py`、`.agents/skills/verify/SKILL.md`。実UAC・各CPUでの動作は指定環境で確認する。 |
| ベンチ・性能受け入れ | `c508e3a`、`d9c6e9a`、`3272bd9`、`3d33d44`、`fea02ad`。Issue #17、#24、#32、#35 | 失敗した周回や前回のレポートを成功に数えず、並行・中断した比較で共有設定を書き換えない。プロセスツリーの RSS、切断と再接続、各生徒の回収を別々に観測する。 | `tests/unit/test_benchmark_replays.py`、`tests/unit/test_acceptance.py`、`tests/unit/test_disconnect_injection.py`、`tests/unit/test_scale_bench.py`。丸め済み値による境界判定は基点に残り、今回の `fa06577` が追加で保護する。 |
| 試験と証拠自体の誤判定 | `73a1dd4`、`f4f7728`、`a8ac68e`、`e97e068`、`6e8bd80`、`7d188c6`、`df2dd6e`、`f04f458`、`fa36641`。Issue #86、#97、#117、#173、#186 | モデル準備を待てる制限時間を設ける。公開契約を入口にし、プロセス識別子は完全に書いてから公開する。失敗・中断・古い証拠を合格へ昇格させない。 | `scripts/formal/test_process_markers.py`、`qa_checks/test_story_tracker_evidence.py`、`tests/unit/test_architecture.py`、`tests/unit/test_verify_instance_cleanup.py`、`tests/unit/test_teacher_guide.py`。#186 では clone で解決できる同期 SHA に直した。すべての将来の squash 後も解決できることを保証する CI は確認していない。 |

## 残存課題

- 最優先は、確定保存中に書き込みが失敗しても暫定記録を回収できるようにすること。`--runxfail` で旧内容との一致が失敗する。Windows の保護された DACL と Linux の所有者限定モードの両方を満たす保存方式を改めて検証する。個別権限は現行実装で維持され、単純なファイル置換の試作で失われた。[記録の書き込み失敗 #252](https://github.com/s-ictokuyama-glitch/LinguaBridge/issues/252)
- 初期レビュー10件はすべて本文を照合した。ネットワーク・録音・UX・診断など、1コミットが複数の系統を含む例がある。設計変更の `f4d6645` は同一接続の再参加、`704c6e3` は TLS の終了期限、`8c6228b` は旧サーバーの字幕を消す処理も含む。外側の PR タイトルだけでは見落とす。
- 古いベンチの `--report-from` が音源なしで動くこと、旧ダウンロード時の候補選択順、旧ログの重要度など、すべての細目を専用の現行回帰テストまで対応付けられたわけではない。旧方式から既定エンジンが変わった部分もある。
- #54、#55、#117、#228 の該当修正は基点に入っている。モデルの意味品質は既存の [NLLBの翻訳 #53](https://github.com/s-ictokuyama-glitch/LinguaBridge/issues/53) と [授業音声の誤認識 #89](https://github.com/s-ictokuyama-glitch/LinguaBridge/issues/89) で追跡する。#123 は同一接続の役割変更条件、#151 は現地受入、#97 は証拠検証テストの過去の不安定さを扱う。
