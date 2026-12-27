# 授業への参加

生徒は先生画面の4桁コードを入力するか、参加URLを開き、言語を選んで授業へ参加する。前回の言語が引き続き利用できれば選択済みになる。

## Sub-features

- `join-manual` はコード手入力で参加する。
- `join-query` は `/?code=...` のコードを自動入力する。
- `join-language` は設定された言語を選び、選択した言語で開始待ちを表示する。標準設定はen/zh。
- `join-invalid` は誤コードを拒否し、正しいコードで再試行できる。
- `join-qr` は先生画面のQRを読み、参加URLへ移る。

## How to get to it (user POV)

先生が `/teacher` の参加コードを案内する。生徒は `/` へ手入力で入るか、先生画面のURLまたはQRから入る。

## Driving it with Playwright

Preconditions:

- 空runのdoctorが成功し、先生画面の `#start-btn` がenabledになっている。

- **手入力とクエリ。** `.venv/Scripts/python.exe .agents/skills/verify/scripts/student_preferences.py --run-dir "$verifyRun"` を実行する。`result.json` の `actions[].action` に `manual_code_join` と `query_code_join` が揃い、先生の接続数が1になる。
- **全角入力とURLの確認。** 言語ボタンの表示を待ってから、全角数字の参加コードを `#code-input` に入力し、半角4桁に変わることを確認する。言語を保存していない別の生徒contextで `/?code=<4桁>&from=qr#join` を開き、入力欄にコードが残り、アドレスバーが `/?from=qr#join` になることを確認する。`#join-btn` が無効なことを確認する。`#lang-options button[data-code="zh"]` を選ぶとボタンが有効になる。押して `#caption-screen` の表示を確認する。
- **誤コード。** 別の生徒contextで `#code-input` に先生のコードと異なる4桁をfillし、`#lang-options button[data-code="en"]`、`#join-btn` をclickする。`#join-error` は `Wrong join code`、字幕画面はhidden。入力欄が再び有効になったら正しいコードで再試行し、エラーが消えて先生の接続数が1人増えることを確認する。
- **参加の連打。** 上の誤コード送信で、参加ボタンを1回押す代わりに次を実行する。サーバーの応答前に入力が無効になることと、拒否までに開いたWebSocketが1本であることを確認する。

  ```python
  sockets = []
  student.on("websocket", sockets.append)
  locked = student.locator("#join-btn").evaluate("""button => {
      button.click()
      button.click()
      return button.disabled && document.querySelector('#code-input').disabled
          && document.querySelector('#lang-options').inert
  }""")
  expect(student.locator("#join-error")).to_have_text("Wrong join code")
  assert locked and len(sockets) == 1
  ```

  正しいコードで再試行する。補助試験 `.venv/Scripts/python.exe scripts/qa_browser.py --story JOIN-03` では、古い接続の通知が届いても字幕画面に留まることも確認する。

- **QR。** 開始前の先生画面で `#qr` の画像を保存し、QRの周囲に白い余白が残っていることを確認する。`getComputedStyle` でも白背景とpaddingを照合する。余白の表示確認とQR復号は別に記録する。補助ケースは `.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_lan_teacher_url_qr_and_caption`。実NICの自己アドレスへの参加URL、QRのOpenCV復号、字幕までを確認する。物理スマートフォンで先生画面のQRから入る入口は別途実行する。

## Gotchas

- コード照合の失敗は接続元IPと役割の組ごとに数える。同じIPでも先生と生徒は別々に扱い、5回の失敗でその役割を60秒間ブロックする。成功で消える失敗回数もその組だけ。誤コード確認は1回に留める。
- 生徒画面の再読み込みは参加画面へ戻る。表示設定の保持と自動再参加は別の挙動。
- loopbackのクエリ経由参加は学校LAN到達性やカメラのQR読取りを証明しない。
- 生徒数の統計は既定で2秒間隔。実効設定の `monitoring.stats_interval_s` を確認し、`expect` で値の更新を待つ。
