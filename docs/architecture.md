# Live Translation の変更先

学校のサーバーPCが先生の日本語音声を受け取り、その授業で選ばれた言語ごとに翻訳する。生徒の端末には字幕を送る。学校での起動に必要な Python、モデル、Web 資材は配布パッケージに含める。利用者向けの用語と既存データの扱いは [CONTEXT.md](../CONTEXT.md) と [配布の ADR](adr/0001-portable-bundled-python-distribution.md) に従う。

## 依存とデータの流れ

下図は授業中の処理を読む順序を示す。Python の各モジュールの実行時 import は、リポジトリ直下で `python scripts/check_architecture.py --dot` を実行すると DOT で取得できる。関数内の明示的な import も対象にする。[依存規約](adr/0004-server-import-boundaries.md)

```mermaid
flowchart LR
    T[先生の AudioWorklet] -->|PCM16| WS[Connection]
    WS -->|参加・授業操作| L[Lesson]
    WS -->|先生の音声| P[Pipeline]
    L -->|受理開始・停止・flush| P
    P --> A[VAD・AsrBacklog・ASR・TurnAssembler]
    A -->|確定した発話| C[CaptionDelivery]
    C --> H[CaptionHistory]
    C --> M[TranslationCache・翻訳エンジン]
    C --> R[Roster・ClientSender]
    P -->|原文・統計| R
    R --> S[先生画面・生徒画面]
    L --> D[SessionRecorder]
```

## 状態と公開操作

| 変更したいもの | 状態を持つ場所と利用側の契約 | 主な検証 |
| --- | --- | --- |
| 授業、在席、権限 | `Lesson.join/leave/control` が授業状態・自動一時停止・記録切替を決める。`Roster` が現役の接続を持ち、`Connection` が入力ごとに在席と役割を確認する。送信元制限は ASGI の `SourceAccess`、参加失敗回数は `JoinRateLimiter` が持つ。 | `test_lesson.py`、`test_ws_boundary.py`、[アクセスの ADR](adr/0003-school-access-and-teacher-code.md) |
| PCM と音声認識 | 先生ページの `createMicrophone` が機器の選択、未完了の取得要求、トラックと音声グラフを持つ。授業の開始・一時停止はページ側が決め、マイクから受けた PCM を WebSocket へ送る。Worklet がマイク入力を変換する。`Pipeline.feed_audio/flush_audio` が受け、`VoiceSegmenter` が残りの PCM、`AsrBacklog` が受理済みの音声、`TurnAssembler` が未確定の文を持つ。 | `test_pipeline_lifecycle.py`、`test_asr_backlog.py`、[音声の有界検証](../scripts/formal/README.md) |
| 字幕、履歴、翻訳キャッシュ | `CaptionHistory` が発話番号を付ける。ライブ配信、再接続、言語切替の字幕は `CaptionDelivery` の `_caption_payload` で同じ形式になる。`CaptionDelivery` が必要な言語、ジョブの優先度、再配信を決める。同じ発話の訳は `Utterance.translations` に付く。別の発話をまたぐ再利用は `TranslationCache` が原文・言語・エンジン・モデル版をキーに扱う。 | `test_caption_history_refresh.py`、`test_caption_language_switch.py`、`test_mt_cache.py` |
| 宛先と送信待ち | `Roster` が参加者を引き、接続ごとの `ClientSender` が送信順、容量、切断を扱う。言語切替時は `CaptionDelivery` が生徒ごとの配信済み言語と履歴更新を管理する。 | `test_caption_backpressure.py`、[遅い接続の検証](../scripts/formal/slow_student_continuity.md) |
| モデルの準備、エラーと回復 | `server.engines` の `build_asr_engine` と `build_mt_engine` が設定に対応するエンジンを組み立てる。配布時のスモークテストと授業サーバーが同じ入口を使う。`ASREngine` と `TranslationEngine` が推論の契約。`Runner` が成功・期限超過・例外を返す。注入したエンジンの直列実行と、本番の子プロセス再生成はそれぞれ `InferenceRunner` と `ProcessInferenceRunner` が担う。 | `test_inference.py`、`test_inference_process.py`、[準備期限の検証](../scripts/formal/inference_startup.md) |
| 記録、診断、計測 | `Lesson` が保存の順番と再試行を決め、`SessionRecorder` がファイルを書き出す。字幕履歴と記録は同じ発話を参照し、後から届いた訳も保存できる。`Pipeline.stats_snapshot` が ASR と字幕配信の統計を先生に渡す。`LatencySamples` が各指標の直近20標本と整数中央値を扱い、各処理がどの事象を1標本とするかを決める。起動時にログの出力レベルを設定し、各モジュールのロガーが運用イベントを記録する。`server.diagnostics` は Windows の観測結果を集め、タイムアウト時も取得済みの項目を返す。 | `test_recording.py`、`test_stats_breakdown.py` |
| Web のメッセージと画面状態 | `ws_protocol.py` が JSON メッセージを定義する。先生は受理済みの先生コードを持ち、接続交代時に送信を止める。生徒は `CaptionRecovery` の連続確定番号を次の参加時に送る。閲覧中の履歴挿入では同じカードの画面位置を保つ。表示設定は端末に保存する。色・記号は `signage.css`、生徒向け文言は `i18n.js` が持つ。 | `test_server_protocol.py`、[画面の ADR](adr/0002-school-signage-visual-language.md) |
| 設定、接続先、起動 | `load_config` が基の YAML と現地の上書きを検証し、`AppConfig` を返す。モデルと Web は本体領域、証明書と記録は指定された現地データ領域を使う。`Publication` が選択した NIC、URL、TLS の状態を持つ。開発機の環境変数展開は設定のパス解決に集める。 | `test_config_layers.py`、`test_publication.py`、`test_launcher_mode.py` |
| 配布と開発ツール | `build_package.py` が選択したモデル、埋め込み Python、DLL、起動前検査をまとめる。`replay_ab.py` は比較設定を実行単位で固定し、`replay_client.py` が授業を再生する。WebSocket の試験用操作は `tests/helpers.py` で定義し、QA の証拠は生成時・読取時の両方で入力ファイルを照合する。配布済みデータや過去の実測値を新しいコードの試験結果として数えない。 | `test_build_package.py`、`qa_checks/`、[現地確認](field-verification-checklist.md) |

## 並行して変更するとき

配布する契約は、HTTP・WebSocket の経路とペイロード、PCM の形式、設定のキーと重ね順、現地データの形式である。担当領域に対応する検証から始め、統合時に `python -m pytest` と `python -m mypy` を実行する。履歴復元、推論の再生成、マイク再取得など、処理順序が結果に影響する変更には [有界検証の一覧](../scripts/formal/README.md) がある。実機・実モデル・配布パッケージにはそれぞれ別の受け入れ手順がある。[開発・配布手順](../README.md)

[計測設定の ADR](adr/0005-replay-config-ownership.md) ・ [改善の進捗と未決事項](architecture-progress.md)
