# 先生の授業操作

先生はマイクを許可して開始し、一時停止、再開、終了を操作する。生徒のバナーが同じ状態へ変化する。

## Sub-features

- `lesson-teacher-join` はサーバーPCからの自動参加と別端末での先生コード入力を扱う。
- `lesson-start` は開始から配信中へ進む。
- `lesson-pause` は一時停止と再開を行う。
- `lesson-end-live` と `lesson-end-paused` は配信中と一時停止中の両方で終了の取り消しと確定を試す。
- `lesson-restart` は終了後に次の授業を開始する。
- `lesson-responsive` は狭い先生画面でも開始・一時停止・終了を画面内に表示する。
- `lesson-monitoring` はマイク入力メーター、生徒数・言語内訳、遅延の内訳・翻訳キャッシュ、無音・過負荷警告を扱う。
- `lesson-preview` は生徒向けの直近の訳文を言語別に確認する。
- `lesson-partial` は任意設定の先生専用暫定文字起こしを扱う。
- `lesson-microphone` は入力機器と集音モードの選択、拒否後の再試行を扱う。
- `lesson-microphone-recovery` は音声処理が休止した場合や入力トラックが終了した場合に、先生の再開操作で収音と字幕が戻ることを確認する。
- `lesson-teacher-reconnect` は先生切断時の自動一時停止と、先生復帰時の自動再開を扱う。
- `lesson-page-rejoin` は配信中に先生ページを再読み込みした後のマイク再開を扱う。

## How to get to it (user POV)

サーバーPCの `/teacher` を開くと自動で参加する。別端末では起動案内の先生用HTTPS URLを開き、サーバーPCの起動案内または先生画面で確認した6桁の先生コードを入力する。参加後に授業を操作できる。入力機器は `#mic-select` で選ぶ。

## Driving it with Playwright

Preconditions:

- 先生・生徒は独立したcontextを使う。配信の操作は両者の参加後に行い、実経路ではマイクと検証用発話を用意する。

- **サーバーPCでの参加。** loopbackの `/teacher` を開き、`expect(teacher.locator("#start-btn")).to_be_enabled(timeout=15000)` で参加を待つ。先生画面は最初に最大12秒かけて参加情報を取得するため、ページ読込直後のボタン状態では判定しない。`#local-teacher-code` は最初は伏字。`#toggle-local-teacher-code` を押し、半角数字6桁の表示と再度押した後の伏字を確認する。
- **別端末での参加。** サーバーPCと異なる接続元を持つ端末と、先生用HTTPS URLを用意する。先生画面で入力欄 `#teacher-code` が見え、開始・記録の操作が無効であることを確認する。誤った6桁を1回だけ送信して拒否を確認し、正しい先生コードで再試行する。参加後に開始・記録が有効になることを確認する。現地でのマイク確認は [学校での受入 S6](../../../../docs/school-access-field-acceptance.md#学校で試す) に従う。
- **狭い先生画面。** `teacher.set_viewport_size({"width": 360, "height": 800})` にし、`#start-btn`、`#pause-btn`、`#end-btn` の `bounding_box()` を読む。各ボタンの左端が0以上、右端が360以下で、横スクロールせず操作欄を見渡せることを確認する。全画面画像も保存し、配信操作前に元のviewportへ戻す。
- **開始。** `teacher.locator('#start-btn').click()`。マイク許可後、先生 `#session-state` が `配信中`、英語生徒 `#session-banner` が `Live`。発話後の字幕まで確認する。
- **集音モード。** `#mic-preset` で「ピンマイク」(`lavalier`) と「教室内蔵マイク」(`classroom`) を選び、選択値を照合する。配信中に切り替えた場合は `#mic-notice` と切替後の字幕も確認する。
- **マイクの選択。** 入力機器名を取得できるまで `#mic-select` は無効。権限を許可し、別の入力機器を選ぶ。「マイクを切り替えました。」と表示されたら、新しい機器で発話し、生徒側の字幕を確認する。切替に失敗した場合は `#mic-notice` に警告が出て元の機器で収音を続ける。`.venv/Scripts/python.exe scripts/qa_browser.py --story MIC-01 --story MIC-02 --story MIC-03` で選択、再読込後の保持、機器が見つからない場合の既定値への復帰、切替失敗を模擬できる。
- **停止と再開。** `teacher.locator('#pause-btn').click()`。先生は `一時停止中`、生徒は `Paused`。`#pause-btn` がdisabled、`#start-btn` が「再開」になったことを確認し、`teacher.locator('#start-btn').click()` で再開する。停止直前の未確定発話は確定字幕になる場合がある。停止後の音声が字幕へ追加されず、再開後の新しい発話が届くことを確認する。
- **音声入力の復旧。** 配信中にトラックが終了するか音声処理が休止すると、`#mic-notice` で知らせて自動再開を試みる。復旧しなければ「マイクを再開」を押し、新しい発話の字幕を確認する。次の補助試験 `.venv/Scripts/python.exe scripts/formal/teacher_audio_browser.py --json "$verifyRun/teacher-audio-browser.json"` は別の試験サーバーと実Edgeの合成入力、模擬の音声認識・翻訳を使う。開始後、音声のバイナリ送信が15件以上になったら一時停止し、英語・中国語の字幕を各1件確認する。通常の再開、AudioContextの休止、入力トラックの終了の3条件で `#start-btn` を押す。再開後にAudioContextが `running`、トラックが `live` で非ゼロPCMが送られ、再度一時停止した後に両言語の字幕が増えていることをJSONで確認する。
- **終了。** 配信中と一時停止中の両方で `teacher.locator("#end-btn").click()` を行う。`#end-confirm-group` が開き、生徒の `Live` または `Paused` が変わらないことを確認する。`#end-cancel-btn` またはEscapeで閉じ、もう一度「終了」を押す。`teacher.locator("#end-confirm-btn").click()` で「終了を確定」を押して初めて、先生が `終了`、英語生徒が `Class has ended` になる。
- **次の授業。** 終了後も先生・生徒を同じ画面に残し、先生の `#start-btn` で開始する。先生が「配信中」、英語生徒が `Live` に戻るのを待つ。同じrunで配信中と一時停止中からの終了を順に試せる。
- **先生の切断と復帰。** 英語生徒が `Live` の間に先生だけのcontextを `set_offline(True)` にし、`teacher.evaluate('state.ws.close(1000, "verification outage")')` で既存接続を閉じる。生徒が `Paused`、先生の操作ボタンがdisabledになることを確認する。`set_offline(False)` 後、先生の自動再接続と生徒の `Live` 復帰を待つ。先生が手動で一時停止した授業は自動再開の対象にしない。補助ケースは `.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_teacher_disconnect_flush_and_resume`。
- **先生ページの再読み込み。** 配信中に両言語で字幕を1件以上確認し、先生だけ `teacher.reload()` する。再参加後、先生は「配信中」、英語生徒は `Live` でも、収音の準備ができていなければ `#start-btn` が「マイクを再開」になる。押してから新しい発話を送り、先生の原文と両言語の字幕に同じ新しい `seq` が届くことを確認する。授業を再開始する `control` の `start` は送られない。
- **補助ケース。** `.venv/Scripts/python.exe scripts/qa_native_browser.py --story TEACH-03 --story TEACH-04` は停止・終了のサーバー契約を確認する。`.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_mic_denied_same_tab_retry_to_caption` は権限拒否と再試行を模擬する。
- **ブラウザー音声API。** `.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_http_audio_worklet` は実getUserMedia・AudioWorklet・WSへChromiumの合成入力を通す。
- **翻訳プレビュー。** 先生の `#translation-preview summary` を開き、英語と中国語の生徒がいる状態で発話する。各言語の `.preview-lang[data-lang="en"] .preview-item` または `zh` の `#発話番号 訳文` を、生徒の `.card` の `data-seq` と `.text` に照合する。表示は各言語の直近2件まで。
- **状況と警告。** 「詳しい状況」を開く。配信中に `#mic-meter-bar`、`#stat-students`、`#stat-langs` と遅延内訳を読み、入力と参加者の変化に追従することを確認する。補助ケース `.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_silence_warning_lifecycle_and_swap --scenario native_overload_audio_and_mt_then_clear` で無音・過負荷警告の表示と解除を確認する。閾値は実効 `monitoring` 設定を読む。
- **翻訳キャッシュ。** 「詳しい状況」の `#stat-cache` を先生側のWebSocketで受け取った `stats` と照合する。`mt_cache_hits` が0なら `—`。1件以上なら `mt_cache_hit_rate` を百分率にして整数に四捨五入した値と節約件数が表示される。率が0.286で3件なら `29% (3件節約)` になる。
- **暫定文字起こし。** `partial.enabled` がONの設定と、確定前に暫定認識できる音声が必要。先生の `#partial` が更新され、確定・停止・終了時に消えることを確認する。既定OFFでは到達できない。`.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_partial_on_replaces_final_pause --scenario native_partial_off_is_default` はfake ASRによる表示契約と既定設定の補助確認で、実認識の証明ではない。

## Gotchas

- 先生を別タブで開くと後勝ちになり、古いタブはcode 4000で切断される。単なる観測用に先生contextを増やさない。
- マイクにはsecure contextが必要。このPCのloopback HTTPか、証明書を準備したHTTPSを使う。
- 合成入力のケースは物理マイクや実ASR精度を証明しない。開始表示だけで収音成功としない。
