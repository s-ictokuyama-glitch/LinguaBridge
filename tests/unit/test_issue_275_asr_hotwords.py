"""Issue #275: Haas-ja ONNX 教科用語バイアス（hotwords）とデコード最適化の単体テスト。"""

from __future__ import annotations

import pickle
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from server.asr import haas_onnx_engine as haas_mod
from server.asr.haas_onnx_engine import HaasOnnxEngine, VerifiedSnapshot, _HaasDecoder
from server.asr.hotwords import ContextGraph, HotwordEntry, load_hotwords
from server.config import AppConfig, AsrConfig, HaasOnnxConfig, ModelsConfig, load_config
from server.engines import asr_engine_factory, build_asr_engine

ROOT = Path(__file__).resolve().parents[2]


# --- 1. hotwords ファイル読み込み & 設定検証 ---


def test_load_hotwords_ignores_comments_and_blanks_and_parses_weights(tmp_path: Path):
    path = tmp_path / "subject.txt"
    path.write_text(
        "\ufeff# 地理用語\n"
        "\n"
        "  緯度  \n"
        "経度 :4.5\n"
        "夏至\t2.5\n"
        "  # 途中コメント\n"
        "北回帰線\n",
        encoding="utf-8",
    )

    entries = load_hotwords(path)

    assert entries == (
        HotwordEntry("緯度", None),
        HotwordEntry("経度", 4.5),
        HotwordEntry("夏至", 2.5),
        HotwordEntry("北回帰線", None),
    )


def test_load_hotwords_reads_bundled_geography_file():
    entries = load_hotwords(ROOT / "server/asr/hotwords/geography.txt")
    terms = {entry.term for entry in entries}
    assert len(entries) >= 70
    assert {"緯度", "経度", "水半球", "夏至", "冬至", "北回帰線", "対蹠点"} <= terms
    assert all(entry.score is None for entry in entries)


def test_load_hotwords_none_and_missing_and_invalid_weights(tmp_path: Path):
    assert load_hotwords(None) == ()

    with pytest.raises(FileNotFoundError):
        load_hotwords(tmp_path / "missing.txt")

    for bad_line in ("緯度 :-1.0", "緯度 :nan", "緯度 :inf", "緯度 :abc", "\t3.0"):
        bad_file = tmp_path / "bad.txt"
        bad_file.write_text(bad_line + "\n", encoding="utf-8")
        with pytest.raises(ValueError):
            load_hotwords(bad_file)


def test_haas_onnx_config_defaults_resolution_and_validation():
    cfg = load_config(ROOT / "config.yaml")
    assert cfg.asr.haas_onnx.hotwords_file is None
    assert cfg.asr.haas_onnx.hotwords_score == 3.0
    assert cfg.asr.haas_onnx.resolved_hotwords_file() is None

    geo = HaasOnnxConfig(hotwords_file="server/asr/hotwords/geography.txt", hotwords_score=2.5)
    assert geo.resolved_hotwords_file() == ROOT / "server/asr/hotwords/geography.txt"

    for bad in (-0.1, float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValidationError):
            HaasOnnxConfig(hotwords_score=bad)


# --- 2. ContextGraph（SentencePiece トークン化 & 失敗遷移差し戻し） ---


def _sample_pieces() -> list[str]:
    pieces = ["<unk>"] + [f"<0x{b:02X}>" for b in range(256)]
    pieces.extend(
        ["緯", "度", "井", "戸", "上", "公", "転", "面", "北", "回", "帰", "線", "対", "点", "A", "B", "C", "D", "X"]
    )
    return pieces


def test_context_graph_tokenizes_with_byte_fallback_and_cancels_partial_on_mismatch():
    pieces = _sample_pieces()
    pid = {p: i for i, p in enumerate(pieces)}
    graph = ContextGraph(
        pieces,
        [HotwordEntry("緯度"), HotwordEntry("対蹠点")],
        default_score=3.0,
    )
    assert not graph.empty

    # 対蹠点: 「蹠」は語彙外なので UTF-8 3バイトの byte fallback になる
    bf_ids = graph.tokenize("対蹠点")
    expected_bf = (
        pid["対"],
        *(pid[f"<0x{b:02X}>"] for b in "蹠".encode("utf-8")),
        pid["点"],
    )
    assert bf_ids == expected_bf

    # 途中一致（緯）→ 不一致（上）で未確定スコアが厳密に 0.0 へ差し戻される
    st, d1 = graph.step(graph.root, pid["緯"])
    assert d1 == pytest.approx(3.0)
    st2, d2 = graph.step(st, pid["上"])
    assert st2 is graph.root
    assert d1 + d2 == pytest.approx(0.0)

    # 発話末尾の未確定一致も finalize で 0.0 へ差し戻される
    st_end, d_part = graph.step(graph.root, pid["緯"])
    assert d_part + graph.finalize(st_end) == pytest.approx(0.0)

    # 完全一致（緯度）は 2 * 3.0 = 6.0 が確定し、後続の不一致でも維持される
    s1, delta1 = graph.step(graph.root, pid["緯"])
    s2, delta2 = graph.step(s1, pid["度"])
    s3, delta3 = graph.step(s2, pid["X"])
    assert delta1 + delta2 == pytest.approx(6.0)
    assert delta3 == pytest.approx(0.0)
    assert graph.finalize(s2) == pytest.approx(0.0)
    assert s3 is graph.root


def test_context_graph_nested_prefix_and_suffix_overlap_without_double_counting():
    pieces = _sample_pieces()
    pid = {p: i for i, p in enumerate(pieces)}
    graph = ContextGraph(
        pieces,
        [
            HotwordEntry("公転"),
            HotwordEntry("公転面"),
            HotwordEntry("回帰線"),
            HotwordEntry("北回帰線"),
            HotwordEntry("BC"),
            HotwordEntry("ABCD"),
        ],
        default_score=2.0,
    )

    def run_seq(chars: str) -> float:
        state = graph.root
        total = 0.0
        for ch in chars:
            state, delta = graph.step(state, pid[ch])
            total += delta
        return total + graph.finalize(state)

    # 入れ子接頭辞: 公転 = 4.0、公転面 = 6.0（二重加算なし）
    assert run_seq("公転") == pytest.approx(4.0)
    assert run_seq("公転X") == pytest.approx(4.0)
    assert run_seq("公転面") == pytest.approx(6.0)
    # 接尾辞重複: 回帰線 = 6.0、北回帰線 = 8.0
    assert run_seq("回帰線") == pytest.approx(6.0)
    assert run_seq("北回帰線") == pytest.approx(8.0)
    # 途中接尾辞一致: ABCX は BC のみ確定(4.0)、ABCD は 8.0
    assert run_seq("ABCX") == pytest.approx(4.0)
    assert run_seq("ABCD") == pytest.approx(8.0)
    assert run_seq("ABX") == pytest.approx(0.0)


def test_context_graph_empty_when_score_is_zero():
    graph = ContextGraph(_sample_pieces(), [HotwordEntry("緯度")], default_score=0.0)
    assert graph.empty


# --- 3. 合成 TDT ロジットでのホットワード誘導・非過剰バイアス・無音ガード ---


class _SyntheticJoint:
    """フレーム番号と直前トークン ID に応じて決定的な TDT ロジットを返すモック。"""

    def __init__(self, blank: int, num_durations: int, table: dict[tuple[int, int], dict[int, float]]):
        self._blank = blank
        self._num_durations = num_durations
        self._table = table

    def run(self, _outputs, inputs):
        frame = int(inputs["enc_frame"][0, 0])
        prev_tok = int(inputs["pred_proj"][0, 0])
        logits = np.full((1, self._blank + 1 + self._num_durations), -15.0, dtype=np.float32)
        spec = self._table.get((frame, prev_tok))
        if spec is None:
            logits[0, self._blank] = 0.0
        else:
            for token_id, value in spec.items():
                logits[0, token_id] = value
        # 常に duration = 1（index 1）が最良
        logits[0, self._blank + 1 + 1] = 5.0
        return (logits,)


class _SyntheticPrediction:
    def run(self, _outputs, inputs):
        token = int(inputs["token"][0])
        proj = np.array([[float(token)]], dtype=np.float32)
        return proj, np.zeros((1,), dtype=np.float32), np.zeros((1,), dtype=np.float32)


def _make_synthetic_decoder(
    pieces: list[str],
    table: dict[tuple[int, int], dict[int, float]],
    *,
    hotwords: list[HotwordEntry] = (),
    hotwords_score: float = 3.0,
) -> _HaasDecoder:
    blank = len(pieces)
    dec = object.__new__(_HaasDecoder)
    dec._blank = blank
    dec._durations = [0, 1, 2, 3, 4]
    dec._max_symbols = 10
    dec._pieces = pieces
    dec._unknown = 0
    dec._token_buf = np.empty(1, dtype=np.int64)
    dec._joint = _SyntheticJoint(blank, 5, table)
    dec._prediction = _SyntheticPrediction()
    dec._start = (
        np.array([[float(blank)]], dtype=np.float32),
        np.zeros((1,), dtype=np.float32),
        np.zeros((1,), dtype=np.float32),
    )
    graph = ContextGraph(pieces, hotwords, hotwords_score) if hotwords and hotwords_score > 0.0 else None
    dec._context_graph = graph if (graph is not None and not graph.empty) else None
    dec._root_tokens_arr = (
        np.asarray(dec._context_graph.root_tokens, dtype=np.int64)
        if dec._context_graph is not None
        else None
    )
    return dec


def test_hotwords_promote_target_over_homophone_and_preserve_non_hotword_speech():
    pieces = _sample_pieces()
    pid = {p: i for i, p in enumerate(pieces)}
    blank = len(pieces)

    # ケース1: 同音異義語「井戸」(音響上位) vs hotword「緯度」(2位だが予測文脈+バイアスで逆転)
    homophone_table = {
        (0, blank): {pid["井"]: 0.0, pid["緯"]: -2.5},
        (1, pid["井"]): {pid["戸"]: 0.0, pid["度"]: -5.0},
        (1, pid["緯"]): {pid["度"]: -0.1, pid["戸"]: -6.0},
    }
    encoded = np.arange(2, dtype=np.float32).reshape(-1, 1)

    plain = _make_synthetic_decoder(pieces, homophone_table)
    assert plain._text(plain._decode(encoded)) == "井戸"

    # 理科など別教科リストではバイアスされず「井戸」のまま
    other_subject = _make_synthetic_decoder(
        pieces, homophone_table, hotwords=[HotwordEntry("公転")], hotwords_score=3.0
    )
    assert other_subject._context_graph is not None
    assert other_subject._text(other_subject._decode_with_hotwords(encoded, other_subject._context_graph)) == "井戸"

    # 地理リスト（「緯度」）へ切り替えると「緯度」へ誘導される
    geo = _make_synthetic_decoder(
        pieces, homophone_table, hotwords=[HotwordEntry("緯度")], hotwords_score=3.0
    )
    assert geo._context_graph is not None
    assert geo._text(geo._decode_with_hotwords(encoded, geo._context_graph)) == "緯度"

    # ケース2: 一般語「井上」では 1文字目「緯」が一時候補に入っても 2文字目「上」で失敗差し戻しされ過剰バイアスしない
    general_table = {
        (0, blank): {pid["井"]: 0.0, pid["緯"]: -2.5},
        (1, pid["井"]): {pid["上"]: 0.0},
        (1, pid["緯"]): {pid["上"]: -0.2, pid["度"]: -9.0},
    }
    general_geo = _make_synthetic_decoder(
        pieces, general_table, hotwords=[HotwordEntry("緯度")], hotwords_score=3.0
    )
    assert general_geo._context_graph is not None
    assert general_geo._text(general_geo._decode_with_hotwords(encoded, general_geo._context_graph)) == "井上"


@pytest.mark.parametrize(
    ("term", "gap", "suffix", "expected"),
    [
        ("公転面", 1.0, "転を", "好転を"),
        ("公転面", 1.0, "転", "好転"),
        ("公転面積", 1.0, "転面を", "好転面を"),
        ("公転面", 5.0, "転面を", "公転面を"),
    ],
)
def test_only_completed_hotword_can_displace_acoustic_winner(term, gap, suffix, expected):
    pieces = ["<unk>", "好", "公", "転", "面", "積", "を"]
    pid = {piece: i for i, piece in enumerate(pieces)}
    table = {(0, len(pieces)): {pid["好"]: 0.0, pid["公"]: -gap}}
    previous = "好公"
    for frame, char in enumerate(suffix, start=1):
        for prev in previous:
            table[frame, pid[prev]] = {pid[char]: 0.0}
        previous = char
    encoded = np.arange(len(suffix) + 1, dtype=np.float32).reshape(-1, 1)

    plain = _make_synthetic_decoder(pieces, table)
    assert plain._text(plain._decode(encoded)) == "好" + suffix
    biased = _make_synthetic_decoder(pieces, table, hotwords=[HotwordEntry(term)])
    assert biased._context_graph is not None
    assert biased._text(biased._decode_with_hotwords(encoded, biased._context_graph)) == expected


def test_competing_prefixes_do_not_crowd_out_general_speech():
    pieces = ["<unk>", "校", "公", "高", "光", "長", "転", "度", "線"]
    table = {(0, len(pieces)): {1: 0.0, 2: -1.0, 3: -1.5, 4: -2.0}}
    for prev in (1, 2, 3, 4):
        table[1, prev] = {5: 0.0}
    decoder = _make_synthetic_decoder(
        pieces, table, hotwords=[HotwordEntry(word) for word in ("公転", "高度", "光線")]
    )
    encoded = np.arange(2, dtype=np.float32).reshape(-1, 1)
    assert decoder._context_graph is not None
    assert decoder._text(decoder._decode_with_hotwords(encoded, decoder._context_graph)) == "校長"


def test_hotwords_silence_guard_does_not_hallucinate_on_confident_blank():
    pieces = _sample_pieces()
    pid = {p: i for i, p in enumerate(pieces)}
    blank = len(pieces)
    # 無音フレーム: blank が圧倒的に高く、hotword 先頭トークンは -3.5 程度
    silence_table = {
        (0, blank): {blank: 0.0, pid["緯"]: -3.5},
        (1, blank): {blank: 0.0, pid["度"]: -3.5},
        (1, pid["緯"]): {pid["度"]: -1.0},
    }
    encoded = np.arange(2, dtype=np.float32).reshape(-1, 1)
    dec = _make_synthetic_decoder(
        pieces, silence_table, hotwords=[HotwordEntry("緯度")], hotwords_score=4.0
    )
    assert dec._context_graph is not None
    assert list(dec._decode_with_hotwords(encoded, dec._context_graph)) == []


def test_decoder_without_hotwords_matches_baseline_greedy_exactly():
    pieces = _sample_pieces()
    pid = {p: i for i, p in enumerate(pieces)}
    blank = len(pieces)
    table = {
        (0, blank): {pid["北"]: 0.0, pid["井"]: -1.0},
        (1, pid["北"]): {pid["回"]: 0.0},
        (2, pid["回"]): {blank: 0.0},
        (3, pid["回"]): {pid["帰"]: 0.0},
        (4, pid["帰"]): {pid["線"]: 0.0},
    }
    encoded = np.arange(5, dtype=np.float32).reshape(-1, 1)
    dec = _make_synthetic_decoder(pieces, table, hotwords=[], hotwords_score=3.0)
    assert dec._context_graph is None
    assert dec._text(dec._decode(encoded)) == "北回帰線"


# --- 4. asr_engine_factory の hotwords スナップショット ---


def test_asr_engine_factory_snapshots_hotwords_across_restarts(tmp_path: Path, monkeypatch):
    hw_file = tmp_path / "geo.txt"
    hw_file.write_text("緯度\n経度 :4.0\n", encoding="utf-8")

    fake_snapshot = VerifiedSnapshot(
        model_dir=tmp_path,
        quantization="int8",
        manifest_sha256="0" * 64,
        paths={},
        fingerprints={},
    )
    monkeypatch.setattr(haas_mod, "verify_and_snapshot", lambda _dir, _q: fake_snapshot)

    config = AppConfig(
        models=ModelsConfig(dir=str(tmp_path)),
        asr=AsrConfig(
            engine="haas-onnx",
            haas_onnx=HaasOnnxConfig(
                model="haas-ja-onecompression",
                quantization="int8",
                hotwords_file=str(hw_file),
                hotwords_score=3.0,
            ),
        ),
    )

    engine = build_asr_engine(config)
    assert isinstance(engine, HaasOnnxEngine)
    assert engine.hotwords == (HotwordEntry("緯度", None), HotwordEntry("経度", 4.0))

    factory = asr_engine_factory(config, engine)
    # 起動後にディスク上の用語ファイルを削除・改変しても再起動用ファクトリは元のスナップショットを保持する
    hw_file.unlink()
    rebuilt = pickle.loads(pickle.dumps(factory))()
    assert isinstance(rebuilt, HaasOnnxEngine)
    assert rebuilt.hotwords == (HotwordEntry("緯度", None), HotwordEntry("経度", 4.0))
    assert rebuilt.verified_snapshot == fake_snapshot


def test_haas_onnx_engine_caps_encoder_threads_to_available_cpus(tmp_path: Path, monkeypatch):
    # ONNX セッション作成時に 4 コア環境へ 6 スレッドがそのまま渡されないことを検証
    recorded_threads: dict[str, int] = {}

    class FakeSessionOptions:
        def __init__(self):
            self.intra_op_num_threads = 0
            self.inter_op_num_threads = 0
            self.graph_optimization_level = None
            self.entries: dict[str, str] = {}

        def add_session_config_entry(self, k: str, v: str) -> None:
            self.entries[k] = v

    class FakeSession:
        def __init__(self, path_str: str, opts: FakeSessionOptions, providers=None):
            name = Path(path_str).stem
            recorded_threads[name] = opts.intra_op_num_threads
            assert opts.entries["session.intra_op.allow_spinning"] == "0"
            assert opts.entries["session.set_denormal_as_zero"] == "1"

        def get_providers(self):
            return ["CPUExecutionProvider"]

        def run(self, _outputs, _inputs):
            return (
                np.zeros((1, 640), dtype=np.float32),
                np.zeros((2, 1, 5, 64, 64), dtype=np.float32),
                np.zeros((2, 1, 3, 320, 4), dtype=np.float32),
            )

    fake_ort = SimpleNamespace(
        SessionOptions=FakeSessionOptions,
        GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL=99),
        InferenceSession=FakeSession,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setattr(haas_mod, "_available_cpu_count", lambda: 4)

    (tmp_path / "frontend.json").write_text(
        '{"window": [1.0, 1.0], "mel_filter": [[1.0]], "preemph": 0.97, '
        '"log_zero_guard_value": 1e-6, "pad_to": 16}',
        encoding="utf-8",
    )
    (tmp_path / "decoding.json").write_text(
        '{"blank_id": 2, "durations": [0, 1, 2, 3, 4], "max_symbols": 10}',
        encoding="utf-8",
    )
    (tmp_path / "tokens.json").write_text(
        '{"pieces": ["<unk>", "あ"], "unk_id": 0}',
        encoding="utf-8",
    )
    paths = {
        "frontend": tmp_path / "frontend.json",
        "decoding": tmp_path / "decoding.json",
        "tokens": tmp_path / "tokens.json",
        "encoder": tmp_path / "encoder.onnx",
        "prediction": tmp_path / "prediction.onnx",
        "joint": tmp_path / "joint.onnx",
    }
    _HaasDecoder(paths, threads=6)
    assert recorded_threads == {"encoder": 4, "prediction": 2, "joint": 4}

    # Note 3 regression: hotwords_score=0.0 still activates per-line positive weights
    dec_perline = _HaasDecoder(
        paths, threads=4, hotwords=(HotwordEntry("あ", score=4.0),), hotwords_score=0.0,
    )
    assert dec_perline._context_graph is not None
    dec_disabled = _HaasDecoder(
        paths, threads=4, hotwords=(HotwordEntry("あ"),), hotwords_score=0.0,
    )
    assert dec_disabled._context_graph is None


def test_available_cpu_count_reflects_real_process_affinity():
    import psutil

    proc = psutil.Process()
    orig = proc.cpu_affinity()
    assert orig is not None
    assert haas_mod._available_cpu_count() == len(orig)
    if len(orig) >= 2:
        try:
            proc.cpu_affinity(orig[:2])
            assert haas_mod._available_cpu_count() == 2
        finally:
            proc.cpu_affinity(orig)


def test_consecutive_leaf_and_nonleaf_hotwords_with_blank_between_are_biased():
    # Tokens: 0:<unk>, 1:夏, 2:至, 3:冬, 4:当, 5:緯, 6:度, 7:経, 8:<blank>
    pieces = ["<unk>", "夏", "至", "冬", "当", "緯", "度", "経"]
    blank = len(pieces)

    # Case A: leaf hotword 夏至 -> blank -> 冬至 (acoustic prefers 当 over 冬 by 2.0)
    table_a = {
        (0, blank): {1: 0.0},
        (1, 1): {2: 0.0},
        (2, 2): {blank: 0.0},
        (3, 2): {4: 0.0, 3: -2.0},
        (4, 4): {2: 0.0},
        (4, 3): {2: 0.0},
    }
    dec_a = _make_synthetic_decoder(
        pieces,
        table_a,
        hotwords=[HotwordEntry("夏至"), HotwordEntry("冬至")],
        hotwords_score=3.0,
    )
    encoded = np.arange(5, dtype=np.float32).reshape(-1, 1)
    assert dec_a._context_graph is not None
    assert dec_a._text(dec_a._decode_with_hotwords(encoded, dec_a._context_graph)) == "夏至冬至"

    # Case B: non-leaf hotword 緯度 (prefix of 緯度経度) -> blank -> 冬至
    table_b = {
        (0, blank): {5: 0.0},
        (1, 5): {6: 0.0},
        (2, 6): {blank: 0.0},
        (3, 6): {4: 0.0, 3: -2.0},
        (4, 4): {2: 0.0},
        (4, 3): {2: 0.0},
    }
    dec_b = _make_synthetic_decoder(
        pieces,
        table_b,
        hotwords=[HotwordEntry("緯度"), HotwordEntry("緯度経度"), HotwordEntry("冬至")],
        hotwords_score=3.0,
    )
    assert dec_b._context_graph is not None
    assert dec_b._text(dec_b._decode_with_hotwords(encoded, dec_b._context_graph)) == "緯度冬至"
