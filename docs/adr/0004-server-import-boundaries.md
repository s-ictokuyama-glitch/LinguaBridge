# サーバーの依存方向を配布前に検査する

## 背景

授業の進行、字幕履歴、推論エンジンを別々に変更できるよう、Python の import から境界の違反を検出する。Windows の配布パッケージに開発ツールやテスト環境への依存が紛れ込むと、開発機では動いてもサーバーPCで起動できない。

## 決定

- `server` の明示的な実行時 import を非循環に保つ。関数内の遅延 import も調べる。型注釈専用の条件には `if TYPE_CHECKING` または `if typing.TYPE_CHECKING` を使う。検査はこの表記を型検査専用として扱い、`else` 側の依存を調べる。
- FastAPI、Starlette、Uvicorn との接点は `server.main`、`server.source_access`、`server.serving` に置く。他のサーバーモジュールからこの三つに依存しない。
- サーバーから `scripts`、`tests`、`qa_checks` を import しない。配布検査と評価コードがサーバーの公開操作を呼ぶ。
- 標準ライブラリの AST と `graphlib` で同じグラフを検査・出力する。検査は通常の pytest と GitHub Actions で実行する。新しい HTTP アダプターを設ける場合は、規約と対象モジュールを同じ変更で更新する。

## 検討した案

ディレクトリを層ごとに移す案は、パッケージ・スクリプト・検証から参照される名前を広く変える。今回の規約は現在の配置でも検査できる。全モジュールの依存を許可リストにする案は、同じ責務の内側の変更にも一覧の編集が要る。ここでは実際の配布境界と循環だけを固定する。

この検査は関数呼び出しの向き、動的に組み立てた import 名、実行時の共有オブジェクトを解析しない。これらは契約テストと有界検証（`python scripts/formal/run.py --for <files>`）で確認する。

## 単独で起動する証拠検査

`field_story_evidence.py`、`perf01_evidence.py`、`quality_evidence.py` は、最初のプロジェクト内 import より前に検査対象のファイルを読み取る。共通の Python モジュールを通常の import で読み込むと、そのモジュールの読込が検査より先に起きる。三つの入口に限り、この最初の読取処理を各ファイルに保持する。`test_architecture.py` が `field_story_evidence.py` を基準に、Windows のファイル情報と読取・照合を担う四つの定義の AST が一致することを検査する。各入口の検査対象、集計、報告形式は個別の契約テストが扱う。
