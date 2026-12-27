# 生徒の表示設定

生徒は原文の表示、文字サイズ、テーマ、翻訳言語を変えられる。同じブラウザーで設定を保存できれば、次の参加時にも引き継がれる。

## Sub-features

- `display-original` は原文併記を切り替える。
- `display-size` は小・中・大の3段階を切り替える。
- `display-theme` は自動・ライト・ダークのテーマを切り替える。
- `display-persist` は原文、文字サイズ、テーマと参加言語の選択を再読み込み後にも保持する。
- `display-language` は参加中の言語を切り替え、案内文を更新し、配信に余裕があれば直近の字幕も再翻訳する。
- `display-sheet-close` は閉じるボタン、背景クリック、Escapeでシートを閉じ、設定ボタンへフォーカスを戻す。

## How to get to it (user POV)

生徒として参加し、字幕画面の補助行にある「表示設定」(`#settings-btn`)で下からのシート(`#settings-sheet`)を開き、原文チェックボックス、文字サイズ、テーマ、言語selectを操作する。操作後は `#settings-close` で閉じる。

## Driving it with Playwright

Preconditions:

- 未開始の専用runがready。先生・生徒contextに既存のlocalStorageがない。再読み込み後の保持を確認する場合は、同じオリジンでlocalStorageを読み書きできること。

- **大・原文非表示・保持・言語。** `.venv/Scripts/python.exe .agents/skills/verify/scripts/student_preferences.py --run-dir "$verifyRun"` を実行する。L選択と原文OFF、reloadと再参加、zh変更をtraceと結果で確認する。
- **全サイズ。** 同じ実サーバーの別セッションで `student.locator('#settings-btn').click()` でシートを開いてから `student.locator('#size-buttons button[data-size="s"]').click()` を実行し、`#caption-screen` の `size-s` を確認する。`m`、`l` にも同じ操作を行う。原文ONは `student.locator('#ja-toggle').check()`。`hide-ja` の解除を確認し、`#settings-close` でシートを閉じる。
- **テーマと言語の保持。** 英語で参加し、設定を開く。`#theme-buttons button[data-theme-value="light"]`、`system`、`dark` の順に選ぶ。`html` の `data-theme` は順に `light`、属性なし、`dark` となる。`#lang-select` を `zh` に変更してシートを閉じ、再読み込みする。`html` が引き続きダークで、参加画面の `#lang-options button[data-code="zh"]` に `selected` クラスが付くことを確認する。言語に触れずコードだけ入力して参加し、「等待开始」と先生の「詳しい状況」の `zh: 1` を照合する。
- **シートを閉じる。** 各回 `#settings-btn` で開き、`#settings-close` のclick、`#settings-backdrop` のシート外へのclick、`student.keyboard.press('Escape')` を別々に行う。毎回シートと背景がhiddenになり、`expect(student.locator('#settings-btn')).to_be_focused()` が通ることを確認する。
- **字幕本文。** 英語字幕の配信後に原文ON/OFFを切り替え、`.card .ja` の可視性を確認する。直近のカードの `data-seq` を控え、表示設定で `#lang-select` を `zh` に変える。訳が届くまで原文が代わりに表示されることがあるため、同じ番号のカードで `.text[lang="zh"]` を待つ。中国語の本文を読み、原文とカードの並び順が変わっていないことを確認する。次のライブ字幕も中国語で届くことを確認する。

## Gotchas

- 文字サイズのラベルは日本語・中国語では小/中/大、英語ではS/M/L。操作には表示文言でなく `data-size` を使う。
- 初回の自動proofは字幕が無い状態で、コントロール・CSSクラスと設定保持を確認する。本文の可読性や実翻訳の切替は未検証。
- 保存した言語が現在の選択肢に無い場合は、新たに言語を選ぶ。標準スクリプトは言語を選び直すので、事前選択の検証には上の追加手順を使う。
- 保存を拒否された場合も、そのページでは原文と文字サイズを変更できる。`.venv/Scripts/python.exe scripts/qa_browser.py --story STU-05` の `storage_denied_student` で操作を確認する。保存値を読み出せない状態で再読み込みすると、文字サイズは中、原文は表示に戻る。
- 既存字幕の再翻訳は実効設定の `history_resend` 件まで。翻訳キューが混雑すると履歴の更新を打ち切る場合がある。次のライブ字幕への切り替えは別に確認する。
- 不足する音声を内部字幕注入で補わない。字幕本文の操作は音声を用意してから実行する。
