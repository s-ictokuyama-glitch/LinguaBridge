# LinguaBridge

- 契約・依存検査: `python -m unittest discover -s tests/unit -p test_architecture.py` と `test_repo_contracts.py`
- 型検査: `python -m mypy`
- 有界検証の選択・実行: `python scripts/formal/run.py --for <変更ファイル> --run`
- Issue 管理: GitHub Issues を `gh` で操作する（PR はトリアージ面ではない）。
- 用語と設計根拠: `CONTEXT.md` と `docs/adr/` を参照する。

## 授業経路の変更で選ぶ対照例

| 判断すること | 既存の検査 |
| --- | --- |
| 発話を除外する条件を変えるときは、形の似た正常な列挙・反復・指示語や弱い語頭も残るか確かめる。 | `test_hallucination_filter.py`、`test_mt_filler.py`、`test_vad.py` |
| マイクの混合を変えるときは、逆相で消える声と、独立した音が一時的に逆向きになる例を対にする。両方の声の残り方と、正常時の全標本を比べる。 | `tests/audio_worklet.cjs`、`scripts/formal/run.py` の `microphone-sample-rates` |
| 訳を再利用できるか判断するときは、同じ表記でも直前の説明で意味が変わる例を使う。再送範囲の先頭が移ったあとにも言語を切り替える。 | `test_mt_context_glossary.py`、`scripts/formal/run.py` の `classroom-language-demand` |
| 停止・再準備・言語変更の境界では、処理が先に終わる順と後に終わる順で、配信と保存を照合する。 | `scripts/formal/run.py` の `inference-startup`、`lesson-recording` と `tests/issue_271_student_ui.cjs` |
| 実授業の検査を変えるときは、先頭の字幕だけ届く場合と、最後の保存だけ成功する場合も検査に通らないことを確かめる。 | `test_qa_package_smoke.py`、`test_qa_live_translation_acceptance.py` |
