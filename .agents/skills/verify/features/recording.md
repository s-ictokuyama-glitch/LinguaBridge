# 授業記録

記録がONのときに確定した発話を保存する。先生・生徒双方に記録中を表示し、授業中にJSONLへ逐次追記する。終了時に発話ごとにまとめ、JSONLと言語別Markdownを確定する。

## Sub-features

- `record-default-off` は既定で保存しない。
- `record-indicator` はON/OFF、途中参加、選択言語に応じた表示を扱う。
- `record-files` は終了時の原文・訳文保存を確認する。
- `record-retry` は保存失敗後の警告と、先生が「終了」を押し直して保存する経路を扱う。

## How to get to it (user POV)

先生が `/teacher` の記録チェックボックスをONにして配信し、「終了」→「終了を確定」を押す。保存先は起動設定の `recording.out_dir`。保存できなかった場合は、サーバーPCで保存先を確認してから、もう一度「終了」を押す。

## Driving it with Playwright

Preconditions:

- 専用runの `instance.json.data_dir` を把握している。既存 `sessions/` を使わない。
- 実保存にはON中に1件以上の確定発話が必要。訳文保存には該当言語の生徒が必要。

- **既定値。** 検証用の起動設定は記録を強制的にOFFにする。製品の既定値は上書き前の `config.yaml` で `recording.default_on` が `false` であることを確認する。標準配布版では展開時に保存した `package-config.yaml` を読む。
- **記録OFFでの配信。** `expect(teacher.locator('#record-toggle')).not_to_be_checked()` と両画面の `#record-indicator` が非表示であることを確認する。記録OFFのまま字幕を1件以上確定させてから授業を終了し、専用data以下に `transcript*` が作られていないことを確認する。同じrunに前の授業の記録があれば、配信前後でファイル一覧と内容を照合する。
- **ONと途中参加。** `teacher.locator('#record-toggle').check()`。`#record-indicator` は先生に「● 記録中」、英語生徒に「● Recording」、途中参加した中国語生徒に「● 正在记录」と表示される。記録中に生徒の表示設定で言語を変え、表示も切り替わることを確認する。記録対象の発話を始める前に、先生の「詳しい状況」を開き、`#stat-langs` で英語と中国語の生徒がそれぞれ1人以上いることを確かめる。
- **保存。** ONの間に検証用の日本語を発話する。先生原文とen/zh字幕が届いたら、終了前に `transcript.jsonl` への追記を待つ。原文と翻訳の更新で同じ `seq` が複数行に現れることがある。`#end-btn`、`#end-confirm-btn` の順に押す。「授業記録を保存しました」がサーバーログに出た後、専用dataの `sessions/<日時>/transcript.jsonl` と `.ja.md`、`.en.md`、`.zh.md` を読む。各発話が1行にまとまったJSONLの `seq`、原文、訳文と、各Markdownの本文を画面と照合する。生徒のIPや識別子が含まれないことも確認する。
- **OFF切替。** ON中の発話が確定してから `teacher.locator('#record-toggle').uncheck()` し、別の発話が画面に届くのを待つ。終了後のJSONLに、ON中の発話の `seq` だけがあることを確認する。
- **保存失敗と再試行。** 空の専用runで `tmp/data/sessions` が存在しないことを確認し、そのパスに空ファイルを新規作成する。記録ON中の字幕が届いてから「終了」→「終了を確定」を押す。授業は終了し、先生の `#recording-warning` に「終了」をもう一度押すよう促す警告が出て `#end-btn` が有効になる。先生ページを再読み込みしたら、まず `expect(teacher.locator("#session-state")).to_have_text("終了", timeout=15000)` で再参加を待つ。その後に警告と再試行操作が戻ったことを確認する。自分で作った空ファイルを別名に変え、「終了」を1回押す。終了後の保存再試行には確認操作がない。警告は押した時点で消えるため、保存完了ログとファイルを照合し、同じ `seq` が重複していないことを確認する。
- **補助ケース。** `.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_recording_all_screens` はON/OFFの表示だけを確認する。保存の証明には使わない。

## Gotchas

- 言語別Markdownは保存対象に訳文がある言語について生成される。
- 配布版の `server.stderr.log` には文字コードの異なるネイティブ出力が混じる場合がある。保存完了の判定には、操作後の追記分をバイト列で読み、`"授業記録を保存しました".encode("utf-8")` を探す。
- 「前の授業の音声・翻訳を処理中です」と出た場合は確定保存を待つ。処理中は暫定ファイルがある場合もあり、ファイルの存在だけでは保存完了と判定できない。
- 0発話では保存ファイルが無い。音声が無い場合は `record-files` の前提不足として報告する。
- 記録ファイルは `tmp/data` 以下なので、cleanup前に `artifacts/verify/<run>/recording-evidence/` へコピーする。
