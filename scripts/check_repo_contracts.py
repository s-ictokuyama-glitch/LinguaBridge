"""リポジトリの機械的契約（UI用語・ローカル完結・校内サイン色/コントラスト・DOM/i18n・形式検証レジストリ）を検査する。"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.formal.run import registry_violations

# CONTEXT.md: 利用者向けの表示では内部名・具体モデル名を出さず Live Translation / 翻訳モデルを使う
FORBIDDEN_USER_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("LinguaBridge", r"(?<![A-Za-z0-9_])LinguaBridge(?![A-Za-z0-9_])", "Live Translation"),
    ("Haas", r"(?<![A-Za-z0-9_])haas(?:-[a-z0-9]+)?(?![A-Za-z0-9_])", "翻訳モデル"),
    ("Hy-MT", r"(?<![A-Za-z0-9_])hy-?mt\d*(?![A-Za-z0-9_])", "翻訳モデル"),
    ("NLLB", r"(?<![A-Za-z0-9_])nllb(?:-[a-z0-9]+)?(?![A-Za-z0-9_])", "翻訳モデル"),
    ("Kotoba", r"(?<![A-Za-z0-9_])kotoba(?:-[a-z0-9.]+)?(?![A-Za-z0-9_])", "翻訳モデル"),
    ("Sherpa", r"(?<![A-Za-z0-9_])sherpa(?:-[a-z0-9]+)?(?![A-Za-z0-9_])", "翻訳モデル"),
    ("Whisper", r"(?<![A-Za-z0-9_])whisper(?:-[a-z0-9.]+)?(?![A-Za-z0-9_])", "翻訳モデル"),
    ("ReazonSpeech", r"(?<![A-Za-z0-9_])reazonspeech(?![A-Za-z0-9_])", "翻訳モデル"),
    ("Silero", r"(?<![A-Za-z0-9_])silero(?![A-Za-z0-9_])", "翻訳モデル"),
)

# ADR-0002: JIS Z 9103 の安全色と帯文字色
REQUIRED_JIS_TOKENS: dict[str, str] = {
    "--jis-green": "#00B06B",
    "--jis-yellow": "#F2E700",
    "--jis-orange": "#F6AA00",
    "--jis-red": "#FF4B00",
    "--jis-blue": "#1971FF",
    "--sign-ink": "#000",
}

REQUIRED_STUDENT_IDS = (
    "join-screen",
    "code-input",
    "lang-options",
    "join-btn",
    "join-error",
    "caption-screen",
    "session-banner",
    "record-indicator",
    "speaking-indicator",
    "settings-btn",
    "cards",
    "latest-btn",
    "settings-sheet",
    "ja-toggle",
    "size-buttons",
    "lang-select",
)

REQUIRED_TEACHER_IDS = (
    "session-state",
    "record-indicator",
    "join-code",
    "join-url",
    "qr",
    "start-btn",
    "pause-btn",
    "end-btn",
    "mic-select",
    "record-toggle",
    "transcript",
    "partial",
    "silence-warning",
    "overload-warning",
)


def _strip_comments(text: str, suffix: str) -> str:
    if suffix == ".html":
        return re.sub(r"<!--.*?-->", "", text, flags=re.S)
    if suffix == ".css":
        return re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    if suffix == ".js":
        no_block = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        return re.sub(r"(?m)^\s*//.*$", "", no_block)
    return text


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _relative_luminance(hex_color: str) -> float:
    def channel(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = _hex_to_rgb(hex_color)
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def wcag_contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = _relative_luminance(fg), _relative_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def check_web_terminology(web_dir: Path) -> list[str]:
    """利用者向け HTML/JS に内部名・具体モデル名が露出しないことを検査する。"""
    errors: list[str] = []
    targets = (
        "index.html",
        "teacher.html",
        "connection-help.html",
        "diagnostics-help.html",
        "i18n.js",
        "student.js",
        "teacher.js",
    )
    for rel in targets:
        path = web_dir / rel
        if not path.is_file():
            errors.append(f"web/{rel}: missing file")
            continue
        cleaned = _strip_comments(path.read_text(encoding="utf-8"), path.suffix)
        for label, raw_pattern, replacement in FORBIDDEN_USER_PATTERNS:
            if re.search(raw_pattern, cleaned, re.I):
                errors.append(
                    f"web/{rel}: forbidden user-facing token '{label}' "
                    f"(replace with '{replacement}' per CONTEXT.md)"
                )
    return errors


def check_local_only_assets(web_dir: Path) -> list[str]:
    """CDN URL 禁止と Atkinson Hyperlegible Next フォント同梱を検査する。"""
    errors: list[str] = []
    url_re = re.compile(r"https?://[^\s\"'<>()]+", re.I)
    allowed_local = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\{\{ip\}\})(?:[:/]|$)", re.I)
    for path in sorted(web_dir.glob("*")):
        if not path.is_file() or path.suffix not in {".html", ".css", ".js"}:
            continue
        cleaned = _strip_comments(path.read_text(encoding="utf-8"), path.suffix)
        for match in url_re.finditer(cleaned):
            url = match.group(0)
            if path.name in {"connection-help.html", "diagnostics-help.html"} and allowed_local.match(url):
                continue
            errors.append(
                f"web/{path.name}: external URL '{url}' is forbidden "
                f"(classroom LAN has no internet; bundle assets under web/)"
            )

    woff2 = web_dir / "fonts" / "AtkinsonHyperlegibleNext-wght.woff2"
    ofl = web_dir / "fonts" / "OFL-AtkinsonHyperlegibleNext.txt"
    if not woff2.is_file():
        errors.append("web/fonts/AtkinsonHyperlegibleNext-wght.woff2: missing bundled font")
    if not ofl.is_file():
        errors.append("web/fonts/OFL-AtkinsonHyperlegibleNext.txt: missing font license")

    signage = web_dir / "signage.css"
    if signage.is_file():
        css = signage.read_text(encoding="utf-8")
        if "/static/fonts/AtkinsonHyperlegibleNext-wght.woff2" not in css:
            errors.append(
                "web/signage.css: @font-face must reference /static/fonts/AtkinsonHyperlegibleNext-wght.woff2"
            )
    else:
        errors.append("web/signage.css: missing file")
    return errors


def check_signage_contract(web_dir: Path) -> list[str]:
    """ADR-0002 の校内サイン色・コントラスト・赤=記録専用・記号・明暗契約を検査する。"""
    errors: list[str] = []
    signage_path = web_dir / "signage.css"
    if not signage_path.is_file():
        return ["web/signage.css: missing file"]
    signage = _strip_comments(signage_path.read_text(encoding="utf-8"), ".css")

    tokens: dict[str, str] = {}
    for var, expected in REQUIRED_JIS_TOKENS.items():
        m = re.search(rf"{re.escape(var)}\s*:\s*(#[0-9A-Fa-f]{{3,6}})\s*;", signage)
        if not m:
            errors.append(f"web/signage.css: missing token {var}: {expected};")
            continue
        actual = m.group(1).upper()
        tokens[var] = actual
        if actual != expected.upper():
            errors.append(f"web/signage.css: {var} is {actual}, expected JIS value {expected}")

    ink = tokens.get("--sign-ink")
    if ink:
        for var in ("--jis-green", "--jis-yellow", "--jis-orange", "--jis-red", "--jis-blue"):
            bg = tokens.get(var)
            if bg:
                ratio = wcag_contrast_ratio(ink, bg)
                if ratio < 4.5:
                    errors.append(
                        f"web/signage.css: contrast {ink} on {var} ({bg}) is {ratio:.2f}:1 (< 4.5:1)"
                    )

    # 赤 (--jis-red) は記録中 (.rec) 専用。切断・エラーは黄赤 (--jis-orange) を使う。
    if not re.search(r'\[data-state="disconnected"\][^{]*\{[^}]*var\(--jis-orange\)', signage):
        errors.append(
            "web/signage.css: disconnected state must use var(--jis-orange), never var(--jis-red)"
        )
    for css_path in sorted(web_dir.glob("*.css")):
        raw = _strip_comments(css_path.read_text(encoding="utf-8"), ".css")
        for block in re.finditer(r"([^{}]+)\{([^{}]+)\}", raw):
            selector, body = block.group(1).strip(), block.group(2)
            if "var(--jis-red)" in body and ".rec" not in selector:
                errors.append(
                    f"web/{css_path.name}: var(--jis-red) used in '{selector}'; "
                    f"red is reserved exclusively for recording (.rec), use var(--jis-orange) for errors/disconnect"
                )

    # 状態記号と注意板に異体字セレクタ \FE0E があること
    for state in ("live", "paused", "ended"):
        m = re.search(rf'\[data-state="{state}"\][^{{]*\{{([^}}]+)\}}', signage)
        if not m or "\\FE0E" not in m.group(1).upper():
            errors.append(
                f"web/signage.css: [data-state=\"{state}\"] glyph must include \\FE0E text variation selector"
            )
    if not re.search(r"\.plate::before\s*\{[^}]*\\FE0E", signage, re.I):
        errors.append("web/signage.css: .plate::before must include \\FE0E text variation selector")

    # prefers-reduced-motion: reduce で transition を無効化
    if not re.search(r"prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{[^}]*transition\s*:\s*none", signage, re.S):
        errors.append("web/signage.css: missing prefers-reduced-motion: reduce transition: none rule")

    # 生徒画面はダークモード対応、先生画面はプロジェクター投影のためライト固定
    student_css = web_dir / "student.css"
    teacher_css = web_dir / "teacher.css"
    if student_css.is_file():
        s_raw = _strip_comments(student_css.read_text(encoding="utf-8"), ".css")
        if not re.search(r"prefers-color-scheme\s*:\s*dark", s_raw):
            errors.append("web/student.css: must support @media (prefers-color-scheme: dark)")
    if teacher_css.is_file():
        t_raw = _strip_comments(teacher_css.read_text(encoding="utf-8"), ".css")
        if re.search(r"prefers-color-scheme\s*:\s*dark", t_raw):
            errors.append(
                "web/teacher.css: teacher page must stay light-only for classroom projectors "
                "(remove prefers-color-scheme: dark)"
            )
    return errors


def _parse_i18n_keys(js_text: str) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for lang in ("ja", "en", "zh"):
        m = re.search(rf"\b{lang}\s*:\s*\{{(.*?)\n\s*\}}", js_text, re.S)
        if not m:
            result[lang] = set()
            continue
        keys = set(re.findall(r"^\s*([a-z0-9_]+)\s*:", m.group(1), re.M))
        result[lang] = keys
    return result


def check_dom_and_i18n(web_dir: Path) -> list[str]:
    """必須 DOM ID と HTML data-i18n / i18n.js 全言語の整合性を検査する。"""
    errors: list[str] = []
    index_path = web_dir / "index.html"
    teacher_path = web_dir / "teacher.html"
    i18n_path = web_dir / "i18n.js"

    if index_path.is_file():
        index_html = index_path.read_text(encoding="utf-8")
        index_ids = set(re.findall(r'\bid="([^"]+)"', index_html))
        for req_id in REQUIRED_STUDENT_IDS:
            if req_id not in index_ids:
                errors.append(
                    f"web/index.html: missing required DOM id '#{req_id}' "
                    f"(tests and QA scripts depend on this selector)"
                )
    else:
        return ["web/index.html: missing file"]

    if teacher_path.is_file():
        teacher_html = teacher_path.read_text(encoding="utf-8")
        teacher_ids = set(re.findall(r'\bid="([^"]+)"', teacher_html))
        for req_id in REQUIRED_TEACHER_IDS:
            if req_id not in teacher_ids:
                errors.append(
                    f"web/teacher.html: missing required DOM id '#{req_id}' "
                    f"(tests and QA scripts depend on this selector)"
                )
    else:
        errors.append("web/teacher.html: missing file")

    if not i18n_path.is_file():
        errors.append("web/i18n.js: missing file")
        return errors

    langs = _parse_i18n_keys(i18n_path.read_text(encoding="utf-8"))
    html_keys = set(re.findall(r'data-i18n="([^"]+)"', index_html))
    base_keys = langs.get("ja", set())
    for lang, keys in langs.items():
        if not keys:
            errors.append(f"web/i18n.js: missing language block '{lang}'")
            continue
        missing_html = sorted(html_keys - keys)
        if missing_html:
            errors.append(f"web/i18n.js ({lang}): missing data-i18n keys used in index.html: {missing_html}")
        if lang != "ja" and keys != base_keys:
            missing = sorted(base_keys - keys)
            extra = sorted(keys - base_keys)
            errors.append(
                f"web/i18n.js ({lang}): key set differs from ja (missing={missing}, extra={extra})"
            )
    return errors


def check_form_control_labels(web_dir: Path) -> list[str]:
    """HTML の入力・選択要素すべてにアクセシブルなラベルがあることを検査する。"""
    errors: list[str] = []
    for name in ("index.html", "teacher.html"):
        path = web_dir / name
        if not path.is_file():
            continue
        html = _strip_comments(path.read_text(encoding="utf-8"), ".html")
        for_ids = set(re.findall(r'<label\b[^>]*\bfor="([^"]+)"', html, re.I))
        # Strip controls nested inside <label>...</label> before checking standalone controls
        without_wrapped = re.sub(r"<label\b[^>]*>.*?</label>", "", html, flags=re.S | re.I)
        for m in re.finditer(r"<(input|select|textarea)\b([^>]*)>", without_wrapped, re.I):
            tag, attrs = m.group(1).lower(), m.group(2)
            if re.search(r'\btype\s*=\s*"hidden"', attrs, re.I):
                continue
            has_aria = bool(re.search(r'\b(?:aria-label|aria-labelledby)\s*=\s*"[^"]+"', attrs, re.I))
            id_m = re.search(r'\bid\s*=\s*"([^"]+)"', attrs, re.I)
            elem_id = id_m.group(1) if id_m else ""
            if not has_aria and elem_id not in for_ids:
                ident = f"#{elem_id}" if elem_id else f"<{tag}>"
                errors.append(
                    f"web/{name}: form control {ident} lacks accessible label "
                    f"(add <label for=\"{elem_id or '...'}\">, wrap in <label>, or add aria-label)"
                )
    return errors


def check_web_xss_safety(web_dir: Path) -> list[str]:
    """自前 JS (web/*.js) で innerHTML / outerHTML / insertAdjacentHTML を禁止する。"""
    errors: list[str] = []
    sink_re = re.compile(r"\.(?:innerHTML|outerHTML)\s*=|\.insertAdjacentHTML\s*\(")
    for path in sorted(web_dir.glob("*.js")):
        cleaned = _strip_comments(path.read_text(encoding="utf-8"), ".js")
        if sink_re.search(cleaned):
            errors.append(
                f"web/{path.name}: HTML injection sink (.innerHTML/.outerHTML/.insertAdjacentHTML) is forbidden; "
                f"use textContent or DOM APIs instead"
            )
    return errors


def check_markdown_links(root: Path) -> list[str]:
    """主要ドキュメント内の相対 Markdown リンク切れを検査する。"""
    errors: list[str] = []
    docs: list[Path] = []
    for name in ("AGENTS.md", "CONTEXT.md", "README.md"):
        candidate = root / name
        if candidate.is_file():
            docs.append(candidate)
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        docs.extend(sorted(docs_dir.glob("*.md")))
        adr_dir = docs_dir / "adr"
        if adr_dir.is_dir():
            docs.extend(sorted(adr_dir.glob("*.md")))
    fence_re = re.compile(r"```.*?```", re.S)
    link_re = re.compile(r"\[[^\]\n]+\]\(([^)\n]+)\)")
    for doc in docs:
        text = fence_re.sub("", doc.read_text(encoding="utf-8"))
        for m in link_re.finditer(text):
            target = m.group(1).strip()
            if not target or target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            rel_part = target.split("#", 1)[0]
            if not rel_part:
                continue
            resolved = (doc.parent / rel_part).resolve()
            if not resolved.exists():
                errors.append(
                    f"{doc.relative_to(root).as_posix()}: broken relative link '{target}' "
                    f"(remove link or point to an existing file)"
                )
    return errors


def all_violations(root: Path = ROOT) -> list[str]:
    web_dir = root / "web"
    return [
        *check_web_terminology(web_dir),
        *check_local_only_assets(web_dir),
        *check_signage_contract(web_dir),
        *check_dom_and_i18n(web_dir),
        *check_form_control_labels(web_dir),
        *check_web_xss_safety(web_dir),
        *check_markdown_links(root),
        *registry_violations(root),
    ]


def main() -> int:
    problems = all_violations(ROOT)
    for problem in problems:
        print(problem, file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
