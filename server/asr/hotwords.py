"""Haas-ja TDT 向け教科専門用語バイアス（hotwords）読み込みと Aho-Corasick 文脈グラフ。"""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_TRAILING_COLON_WEIGHT = re.compile(r"^(.*\S)\s+:([^\s]+)$")


@dataclass(frozen=True)
class HotwordEntry:
    """hotwords ファイルの1行分。score が None のときは既定の hotwords_score を使う。"""

    term: str
    score: float | None = None


def _parse_weight(raw: str, *, line_no: int) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"hotwords の重みが数値ではありません（{line_no}行目）: {raw!r}") from exc
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(f"hotwords の重みは0以上の有限値にしてください（{line_no}行目）: {raw!r}")
    return value


def load_hotwords(path: Path | None) -> tuple[HotwordEntry, ...]:
    """UTF-8 の用語ファイルから空行・`#` コメント行を除いた用語列を返す。

    書式:
    - 1行1用語（例: `緯度`）
    - 任意の行別重み: `緯度 :4.0` または `緯度\\t4.0`
    """
    if path is None:
        return ()
    text = path.read_text(encoding="utf-8-sig")
    entries: list[HotwordEntry] = []
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" in raw_line:
            term_part, weight_part = raw_line.rsplit("\t", 1)
            term = term_part.strip()
            if not term:
                raise ValueError(f"hotwords の用語が空です（{line_no}行目）")
            entries.append(HotwordEntry(term=term, score=_parse_weight(weight_part.strip(), line_no=line_no)))
            continue
        match = _TRAILING_COLON_WEIGHT.match(stripped)
        if match:
            entries.append(
                HotwordEntry(
                    term=match.group(1),
                    score=_parse_weight(match.group(2), line_no=line_no),
                )
            )
            continue
        entries.append(HotwordEntry(term=stripped, score=None))
    return tuple(entries)


class ContextState:
    """Aho-Corasick 文脈グラフの1状態。"""

    __slots__ = ("id", "token", "parent", "depth", "next", "fail", "node_score", "output_score", "is_end")

    def __init__(self, state_id: int, token: int, parent: ContextState | None, depth: int) -> None:
        self.id = state_id
        self.token = token
        self.parent = parent
        self.depth = depth
        self.next: dict[int, ContextState] = {}
        self.fail: ContextState = self
        self.node_score: float = 0.0
        self.output_score: float = 0.0
        self.is_end: bool = False


class ContextGraph:
    """SentencePiece トークン列上の Aho-Corasick 文脈グラフ。

    途中一致中は `node_score` を一時加算してビーム内に保持し、
    不一致（失敗遷移）または発話末尾（`finalize`）では未確定分を差し戻すため、
    一般語の部分一致による過剰バイアスを抑えられる。
    """

    def __init__(
        self,
        pieces: Sequence[str],
        entries: Sequence[HotwordEntry],
        default_score: float,
    ) -> None:
        if not math.isfinite(default_score) or default_score < 0.0:
            raise ValueError(f"hotwords_score は0以上の有限値にしてください: {default_score}")
        self.root = ContextState(0, -1, None, 0)
        self._states: list[ContextState] = [self.root]
        self._piece_to_id: dict[str, int] = {piece: idx for idx, piece in enumerate(pieces)}
        self._step_cache: dict[tuple[int, int], tuple[ContextState, float]] = {}

        root_tokens: set[int] = set()
        max_token_score = 0.0
        term_entries: list[tuple[tuple[int, ...], float]] = []

        for entry in entries:
            score = default_score if entry.score is None else entry.score
            if not math.isfinite(score) or score <= 0.0:
                continue
            token_ids = self.tokenize(entry.term)
            if not token_ids:
                continue
            if score > max_token_score:
                max_token_score = score
            root_tokens.add(token_ids[0])
            node = self.root
            for depth, token_id in enumerate(token_ids, 1):
                nxt = node.next.get(token_id)
                if nxt is None:
                    nxt = ContextState(len(self._states), token_id, node, depth)
                    self._states.append(nxt)
                    node.next[token_id] = nxt
                node = nxt
            term_entries.append((token_ids, score))

        self.root_tokens: tuple[int, ...] = tuple(sorted(root_tokens))
        self.max_token_score: float = max_token_score
        if term_entries:
            self._build_fail_arcs()
            self._assign_scores(term_entries)

    @property
    def empty(self) -> bool:
        return not self.root.next

    def tokenize(self, term: str) -> tuple[int, ...]:
        """最長一致 + SentencePiece UTF-8 byte fallback で用語をトークン ID 列へ変換する。"""
        cleaned = term.strip()
        if not cleaned:
            return ()
        ids: list[int] = []
        pos = 0
        length = len(cleaned)
        piece_to_id = self._piece_to_id
        while pos < length:
            matched: int | None = None
            for end in range(length, pos, -1):
                token_id = piece_to_id.get(cleaned[pos:end])
                if token_id is not None:
                    matched = token_id
                    pos = end
                    break
            if matched is not None:
                ids.append(matched)
                continue
            for byte in cleaned[pos].encode("utf-8"):
                token_id = piece_to_id.get(f"<0x{byte:02X}>")
                if token_id is None:
                    return ()
                ids.append(token_id)
            pos += 1
        return tuple(ids)

    def _build_fail_arcs(self) -> None:
        self.root.fail = self.root
        queue: deque[ContextState] = deque()
        for child in self.root.next.values():
            child.fail = self.root
            queue.append(child)
        while queue:
            u = queue.popleft()
            for token_id, v in u.next.items():
                fail = u.fail
                while fail is not self.root and token_id not in fail.next:
                    fail = fail.fail
                v.fail = fail.next[token_id] if token_id in fail.next else self.root
                queue.append(v)

    def _assign_scores(self, term_entries: list[tuple[tuple[int, ...], float]]) -> None:
        direct_end_score: dict[int, float] = {}
        max_rate: dict[int, float] = {0: 0.0}
        for token_ids, score in term_entries:
            node = self.root
            for token_id in token_ids:
                node = node.next[token_id]
                if score > max_rate.get(node.id, 0.0):
                    max_rate[node.id] = score
            node.is_end = True
            full_score = len(token_ids) * score
            if full_score > direct_end_score.get(node.id, 0.0):
                direct_end_score[node.id] = full_score

        # BFS 順で suffix 終端スコア・確定済みスコア・未確定スコアを整合的に割り当てる
        suffix_end: dict[int, float] = {0: 0.0}
        committed: dict[int, float] = {0: 0.0}
        queue: deque[ContextState] = deque([self.root])
        while queue:
            u = queue.popleft()
            u_committed = committed[u.id]
            for v in u.next.values():
                best_end = max(direct_end_score.get(v.id, 0.0), suffix_end.get(v.fail.id, 0.0))
                suffix_end[v.id] = best_end
                if best_end > u_committed:
                    v.output_score = best_end - u_committed
                    committed[v.id] = best_end
                else:
                    v.output_score = 0.0
                    committed[v.id] = u_committed
                if v.next:
                    v.node_score = max(0.0, v.depth * max_rate[v.id] - committed[v.id])
                else:
                    v.node_score = 0.0
                queue.append(v)

    def step(self, state: ContextState, token: int) -> tuple[ContextState, float]:
        """状態 `state` から `token` を受け取った次の状態とスコア増分を返す。"""
        key = (state.id, token)
        cached = self._step_cache.get(key)
        if cached is not None:
            return cached
        cur = state
        while cur is not self.root and token not in cur.next:
            cur = cur.fail
        nxt = cur.next[token] if token in cur.next else self.root
        delta = nxt.output_score + nxt.node_score - state.node_score
        if not nxt.next and nxt.fail is self.root:
            nxt = self.root
        result = (nxt, delta)
        self._step_cache[key] = result
        return result

    def finalize(self, state: ContextState) -> float:
        """発話末尾で未確定の部分一致スコアを差し戻す。"""
        return -state.node_score
