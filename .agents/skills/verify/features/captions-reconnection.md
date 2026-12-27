# 字幕と接続復元

生徒は選択言語の字幕を受信する。切断時には再接続表示が出て、復帰後は欠けた字幕を補い、画面で字幕カードを発話順に表示する。

## Sub-features

- `caption-delivery` は先生の発話から生徒の訳文を表示する。
- `caption-speaking` は発話中表示と字幕欄の進行表示を扱う。
- `caption-delay` は処理遅延が5,000ms以上のライブ字幕に遅延タグを表示する。
- `caption-follow` はスクロールによる追従停止と最新への復帰を行う。
- `caption-reconnect` は切断中の字幕を復元し、重複を作らない。
- `caption-reconnect-restarted` は授業終了後に再開始しても、生徒の自動再接続が働くことを確認する。

## How to get to it (user POV)

生徒が参加し、先生が配信を始める。字幕欄を上へスクロールすると追従が止まり、「最新へ」で復帰する。
Wi-Fi切断から戻ると自動で再接続する。切断中は「今すぐ再接続」も使える。

## Driving it with Playwright

Preconditions:

- 実経路ではマイクまたはEdgeのWAV入力、複数の検証用発話、独立したen/zh生徒が必要。長文の追従試験には欄を越える字幕数が必要。
- 以下の切断手順は英語生徒で行う。他言語では再接続・配信中バナーの文言が異なる。

- **配信。** 開始後に発話し、`teacher.locator('#transcript li').last` と `student.locator('#cards .text').last` を読む。日本語の原文と選択言語の訳文が対応し、`.card` の `data-seq` が単調に増えることを確認する。
- **発話中表示。** 実効 `partial.speaking_indicator` がONなら、先生の発話中に生徒の `#speaking-indicator` が表示される。発話区間が閉じてASR待ちも解消した後、一時停止、授業終了、接続切断で消えることを確認する。物理的な発話終了直後の消灯を必須にしない。補助ケース `.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_speaking_indicator_lifecycle --scenario native_speaking_after_capture_gap` は途中参加と収音ギャップ後も確認する。
- **進行表示。** 配信中の発話で `#tail-progress[data-stage="speaking"]` を確認する。発話中の通知がOFFになると一時的に `translating` に変わり、これまでの最大 `seq` を超える字幕が届くか、約12秒経つと消える。途中で古い字幕が補われても、それだけでは消えない。翻訳が速い場合はtraceで遷移を確認する。
- **遅延表示。** ライブ字幕の `delay_ms` が5,000ms以上なら `.delay-tag` が表示される。復元字幕は遅延0扱いで、切断時間を理由にタグを付けない。境界値の補助確認は `.venv/Scripts/python.exe scripts/qa_browser.py --story STU-09`。HTTP・WSを置換するUI試験なので実モデルの処理時間の証明には使わない。
- **追従。** `#cards` の `scrollHeight > clientHeight + 40` を確認する。viewportを変えた場合は一度最下部へスクロールしてから、`student.locator('#cards').evaluate('(el) => { el.scrollTop = 0; }')` で上へ戻し、`#latest-btn` の表示を待つ。追従停止中に古い字幕が表示範囲の上に挿入されても、読んでいたカードの位置が変わらないことを確認する。補助試験 `STU-02` では同じ `data-seq` のカードの上端のずれが1px以内かを測る。最後に `student.locator('#latest-btn').click()` で最新カードが見え、ボタンが隠れることを確認する。
- **過去の字幕。** 同じ生徒が連続して150件受信したら、`#cards .card` の件数と先頭・末尾の `data-seq` を読む。`seq` が1から始まる場合、最新を追従中は61〜150。先頭までスクロールして `#load-older-btn` を押すと11〜100、もう一度先頭で押すと1〜90になる。表示は常に90件で、1回に最大50件分移動する。
- **読み返した後の復帰。** 1〜90を表示した状態で `#cards` の下端までスクロールする。51〜140に移り、再び下端まで進むと61〜150に戻る。もう一度過去の字幕を開き、今度は `#latest-btn` を押す。最新のカードが見え、ボタンが隠れることを確認する。
- **手動再接続。** 下の切断手順で `Reconnecting…` と `#reconnect-btn`（英語では「Reconnect now」）を確認する。ネットワークの復旧後、まだ切断中ならボタンを押して `Live` への復帰を確認する。自動復帰が先に完了した場合は手動の経路を未実施とする。
- **切断。** 生徒だけのcontextで `set_offline(True)` を設定する。既存WebSocketが残る場合に備え、`student.evaluate('state.ws?.close(1000, "verification outage")')` で実接続を閉じる。アプリのseqや参加状態、タイマーは書き換えない。`Reconnecting…` を待ち、先生が別の発話を行う。中国語生徒に新しい `data-seq` が届き、英語側にはまだ無いことを記録してから接続を戻す。`set_offline(False)` 後、最大25秒待って `Live` への復帰を確認する。続いて、対象の `data-seq` の英訳が1枚だけ届き、画面のカードが `seq` 順で重複なく並ぶことを確認する。接続の復帰時刻と字幕が揃った時刻を別々に記録する。ライブ字幕と復元字幕は通信上で前後する場合がある。先生contextまで切断しない。
- **終了後の再開始と復帰。** 生徒が参加したまま先生の `#end-btn` → `#end-confirm-btn` の順に押し、`Class has ended` を待つ。先生の `#start-btn` で再開始し、生徒が `Live` に戻った後、上記と同じ生徒contextのofflineとWebSocketのcloseを行う。`Reconnecting…` を観測してからonlineに戻し、最大25秒で `Live`、先生の生徒数が切断前の値に戻ることを確認する。これは再接続の確認で、欠落字幕の復元は上記の発話を伴う切断手順で確認する。
- **補助ケース。** `.venv/Scripts/python.exe scripts/qa_native_browser.py --scenario native_audio_to_caption --scenario native_reconnect_missing_translation`。これは定数PCM・fake ASR/MTと再接続timer制御の経路。追従UIの補助は `.venv/Scripts/python.exe scripts/qa_browser.py --story STU-02`。

## Gotchas

- Edgeでは `set_offline(True)` だけでは既存WebSocketが切れず、字幕を受け続ける場合がある。切断バナーを観測しないまま復元成功としない。上の操作は接続障害の模擬で、学校LANの断線を証明しない。
- ネットワークをOS全体で切ると先生と他runにも影響する。ブラウザーcontext単位で切断を模擬する。
- 再接続時にサーバーが再送する履歴は既定で直近50件。実効設定の `history_resend` を読み、その件数を超える長期切断は全履歴復元の合格条件にしない。
- 字幕が不足してscrollできない場合は前提不足を報告する。ボタン可視性だけを書き換えない。
- モデル再準備中は生徒の `#inference-banner` と先生の `#inference-warning` を確認する。`.card.untranslated` の `.text[lang="ja"]` と `.untranslated-tag` は原文を代わりに表示したもの。訳文の配信成功には数えない。
- 実翻訳の意味精度は文面を読んで判定する。fakeの `[en] 日本語` を翻訳の成功としない。
