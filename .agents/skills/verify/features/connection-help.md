# 接続の案内

生徒は日英中の案内で接続方法を確認する。先生は接続診断ガイドで接続先と診断手順を確認し、設定担当者へ渡す記録を用意する。

## Sub-features

- `help-entry` は生徒の `/connection-help` と先生の `/diagnostics-help` を開く。
- `help-address` は診断ガイドに現在の接続先IPと実効ポートを表示する。
- `help-diagnostics` は診断手順、記録欄とサーバーPCでの詳細コマンドを扱う。

## How to get to it (user POV)

生徒の参加画面で「接続に困ったとき」を押し、言語を選ぶ。先生はページ末尾の「接続診断ガイド（設定担当者・先生向け）」を押す。

## Driving it with Playwright

Preconditions:

- 所有runのdoctorが成功している。先生のページ遷移は配信前に行い、終了後は元の `/teacher` へ戻す。

- **生徒。** 参加前に `student.locator('a[href="/connection-help"]').click()`。`/connection-help` の見出しが日英中併記で、`#help-ja`、`#help-en`、`#help-zh` にWi-Fi、QR・URL、4桁コードの案内がある。診断コマンドは表示されない。
- **先生。** `teacher.locator('a[href="/diagnostics-help"]').click()`。`/diagnostics-help` で「設定担当者向け：診断と次の操作」は初期状態で開いている。`summary` を押して欄が閉じ、先生ページへのリンクが隠れることを確認する。もう一度押して欄を開く。`/healthz` と `/teacher` のリンク先は `href` を読み、loopbackと現在の案内IP、`effective-config.json` のHTTP・HTTPSポートを照合する。`start.bat --diagnose` と記録欄があり、`{{...}}` が残っていないことを確認する。
- **診断コマンド。** 製品CLIを使い、サーバーPCから開いた診断ガイドで確認する。別端末には詳細コマンドが出ない。`-m server.diagnostics` の `--config`、指定した `--config-override` と `--data-root`、`--advertise-ip` の値を `instance.json.command` と照合し、末尾が `--json > connection-report.json` であることを確認する。一時的に選んだIPや起動設定を引き継いで診断する場合は、この詳細コマンドを使う。

## Gotchas

- このページを開いても診断コマンドは実行されない。ページ表示とネットワーク到達性の成功を分けて記録する。
- 専用環境で起動時のIPを失わせ、ガイドを再読み込みする。証明書の自動生成が有効で代替IPを選べれば、診断ガイドは新しいIPを表示する。接続先を決められない間は503となり、別端末向けリンクが消えてサーバーPC内の確認手順が残る。生徒向けの案内は200のまま。
- 別端末HTTPS、証明書警告、学校LAN、配布パッケージの案内は、対応する端末・起動形態で確認する。開発機のloopback表示だけで合格としない。
