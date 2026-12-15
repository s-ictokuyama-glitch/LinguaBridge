# LinguaBridge

- 契約・依存検査: `python -m unittest discover -s tests/unit -p test_architecture.py` と `test_repo_contracts.py`
- 型検査: `python -m mypy`
- 有界検証の選択・実行: `python scripts/formal/run.py --for <変更ファイル> --run`
- Issue 管理: GitHub Issues を `gh` で操作する（PR はトリアージ面ではない）。
- 用語と設計根拠: `CONTEXT.md` と `docs/adr/` を参照する。
