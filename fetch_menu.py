"""学食献立の取得・構造化・通知スクリプト。

処理の流れ
  1. 献立画像を取得し SHA-256 を計算
  2. 罫線からメニューセルを検出（menu_grid.detect_grid）
  3. 画像が前回と同じで、前回 Gemini 解析に成功していれば → キャッシュをそのまま使う
     （献立表は週1回しか変わらないので、Gemini 呼び出しは実質週1回）
  4. 新しい画像なら画像全体を Gemini に渡し「1週間分」を構造化 JSON で取得
  5. Gemini が使えないときはセル単位の簡易 OCR ＋ 料理名辞書補正にフォールバック
  6. menu.json を書き出し、Discord に今日の分を通知
"""
from __future__ import annotations

import argparse
import copy
import difflib
import hashlib
import io
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

import requests
from PIL import Image

from menu_grid import DAY_KEYS, Cell, MenuGrid, cell_image_for_ocr, detect_grid, stitch_cells, width_error

AUTO_NOTIFY_HOURS = (7, 12)  # 自動実行（Worker・予備の定期実行）が通知してよい時間帯（JST、7時以上12時未満）
PARSER_VERSION = 8  # 読み取り方法・週データの形式を変えたら上げる（キャッシュ無効化して読み直す）
PAGE_URL = "https://nitsc.co.jp/cafeteria/"
CAFETERIAS = [
    {
        "id": "cafeteria1",
        "name": "ダイニングホール",
        "short": "ダイニング",
        "source_url": f"{PAGE_URL}#cafeteria1",
        "image_url": "https://nitsc.co.jp/userdata/1menu.png",
        "local_name": "1menu.png",
        "color": 0x0F766E,
        "categories": ["スペシャルランチ", "日替わりランチ", "日工大ランチ"],
        "closed_days": [],
        "extra_categories": [],
    },
    {
        "id": "cafeteria2",
        "name": "キッチン＆カフェ トレビ",
        "short": "トレビ",
        "source_url": f"{PAGE_URL}#cafeteria2",
        "image_url": "https://nitsc.co.jp/userdata/2menu.png",
        "local_name": "2menu.png",
        "color": 0x2563EB,
        "categories": ["日替わりランチ（並）", "鉄板ランチ"],
        "closed_days": ["土"],  # 土曜は休業
        "extra_categories": ["週替わりパスタA", "週替わりパスタB", "週替わりパスタ夏季"],
    },
]

# 改行・カンマ・空白区切りで複数指定できる（テスト用と本番用の両方に送る等）
DISCORD_WEBHOOK_URLS = [u for u in re.split(r"[\s,]+", os.environ.get("DISCORD_WEBHOOK_URL") or "") if u]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
# 公開ページ（GitHub Pages 等）のURL。設定すると通知にリンクが付く
SITE_URL = os.environ.get("SITE_URL", "").strip()
# 先頭から順に試す。404（廃止）は即座に次へ、503/429 のみ1回だけ短く再試行
GEMINI_MODELS = [
    m.strip()
    for m in (
        os.environ.get("GEMINI_MODELS") or "gemini-3.5-flash-lite,gemini-3.8-flash,gemini-3.5-flash,gemini-flash-latest"
    ).split(",")
    if m.strip()
]
GEMINI_TIMEOUT_MS = int(os.environ.get("GEMINI_TIMEOUT_MS") or "45000")
# 1食堂あたりGeminiに使ってよい合計秒数。超えたら即OCRへ切り替えてワークフローを速く終わらせる
GEMINI_BUDGET_S = float(os.environ.get("GEMINI_BUDGET_S") or "90")
# "fallback"（既定）: OCRフォールバック時のみ原本の欄を添付 / "always" / "never"
DISCORD_ATTACH = os.environ.get("DISCORD_ATTACH_IMAGE") or "fallback"

JST = timezone(timedelta(hours=+9), "JST")
WEEKDAY_MAP = {0: "月", 1: "火", 2: "水", 3: "木", 4: "金", 5: "土", 6: "日"}
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}
DISHES_PATH = "dishes.json"
MENU_PATH = "menu.json"
OVERRIDES_PATH = "overrides.json"  # 当日変更（食堂の掲示の手書き修正など）を手で登録するファイル
CLOSURES_PATH = "closures.json"  # 年末年始などの休業期間。期間中は本番へ通知しない
CHANGE_COLOR = 0xEA580C  # Discord の「変更のお知らせ」の色

STATUS_RE = re.compile(r"^(休売|休止|休み|休業日?|定休日?|販売なし)$")
DAY_CLOSED_STATUSES = {"休業", "休業日"}  # この表示の欄がある日は、その食堂ごと休み
NOTE_RE = re.compile(r"(致し|いたします|より販売|出来ません|できません|ございます|ください|下さい|予定|は休止|は中止|は休業|は販売)")


# ---------------------------------------------------------------------------
# 共通: セクションの正規化
# ---------------------------------------------------------------------------
def empty_section(category: str) -> dict:
    return {"category": category, "items": [], "status": None, "notes": [], "kcal": None, "allergens": []}


def normalize_section(sec: dict, category: str) -> dict:
    out = empty_section(category)
    items = [re.sub(r"\s+", " ", str(i)).strip() for i in (sec.get("items") or []) if str(i).strip()]
    notes = [str(n).strip() for n in (sec.get("notes") or []) if str(n).strip()]
    status = (sec.get("status") or "").strip() or None

    kept = []
    for it in items:
        if STATUS_RE.match(it):
            status = status or it
        elif NOTE_RE.search(it):
            notes.append(it)
        else:
            kept.append(it)
    out["items"] = kept
    out["notes"] = notes
    out["status"] = status if not kept else None

    kcal = sec.get("kcal")
    try:
        kcal = int(str(kcal).replace(",", "")) if kcal not in (None, "", 0) else None
    except ValueError:
        kcal = None
    out["kcal"] = kcal if kcal and 100 <= kcal <= 3000 else None
    out["allergens"] = [str(a).strip() for a in (sec.get("allergens") or []) if str(a).strip()]
    return out


def norm_date(s: str) -> str:
    m = re.search(r"(\d{1,2})\s*[/月]\s*(\d{1,2})", s or "")
    return f"{int(m.group(1))}/{int(m.group(2))}" if m else ""


def week_dates(today: date) -> dict[str, str]:
    monday = today - timedelta(days=today.weekday())
    return {k: f"{(monday + timedelta(days=i)).month}/{(monday + timedelta(days=i)).day}" for i, k in enumerate(DAY_KEYS)}


# ---------------------------------------------------------------------------
# Gemini: 画像全体 → 1週間分の構造化
# ---------------------------------------------------------------------------
def build_gemini_prompt(caf: dict) -> str:
    cats = "、".join(caf["categories"])
    extra = (
        f"\n- 表の下に曜日と無関係の枠（{'、'.join(caf['extra_categories'])}）がある。これは \"weekly\" に入れる。"
        if caf["extra_categories"]
        else "\n- \"weekly\" は空配列にする。"
    )
    return f"""これは大学食堂「{caf['name']}」の1週間分の献立表（フォントは創英角ポップ体）です。
表を正確に読み取り、指定のJSONだけを出力してください。

表の構造:
- 列: 月〜土の6日分。最上段に「11月23日(月)」のような日付がある。
- 行（区分）: 上から {cats}。左端に縦書きで区分名がある。{extra}
- 各欄は「料理名（太字）」→「アレルゲン：（赤字）」→「カロリー・蛋白質・脂質・塩分」の順。

出力ルール:
- days は月〜土の6要素。key は "月"〜"土"、date は "11/26" の形式。
- sections は区分ごと（上記の順）。category は上記の区分名をそのまま使う。
- lines: 欄の上半分（料理名・注意書きが太字で書かれた部分）を、上から1行ずつ、見た目どおりに書き起こす。
  - 印字された1行が lines の1要素。短い行や、ソース名だけの行も、前後の行とつなげない。まとめたり、並べ替えたりもしない。料理の区切りの判断もしない（後でプログラムが行う）。
  - text: その行の文字だけ。行頭の空白は含めない。
  - indent: その行が、欄の左端より右（字下げした位置）から書き始めていれば true、左端から書き始めていれば false。
  - 例: 欄が「デミグラス煮込／　　ハンバーグ／青のり／　フレンチフライ／サラダ」（「／」は改行、「　」は字下げ）なら
    [{{"text":"デミグラス煮込","indent":false}},{{"text":"ハンバーグ","indent":true}},{{"text":"青のり","indent":false}},
     {{"text":"フレンチフライ","indent":true}},{{"text":"サラダ","indent":false}}]
  - 「休売」「休止」「休み」とだけ書かれた欄は [{{"text":"休売","indent":false}}] のように、その1行だけ。
- kcal: カロリー欄の整数（空欄なら null）。allergens: 赤字のアレルゲン（例 ["卵","乳","小麦"]、無ければ []）。
- 欄が完全に空白なら lines=[]。
- 読めない文字を推測で埋めない。漢字・カタカナは日本語の表記で（簡体字にしない）。
- 見えた文字をそのまま書く。料理名としてありそうな言葉に直さない。
  「卍」「★」「♪」のような記号や、料理名には珍しい字が入っていることもある。その場合も、そのまま書く。
"""


_SECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string"},
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "indent": {"type": "boolean"}},
                "required": ["text", "indent"],
            },
        },
        "kcal": {"type": "integer", "description": "空欄なら 0"},
        "allergens": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["category", "lines", "kcal", "allergens"],
}
GEMINI_SCHEMA = {
    "type": "object",
    "properties": {
        "days": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "enum": DAY_KEYS},
                    "date": {"type": "string"},
                    "sections": {"type": "array", "items": _SECTION_SCHEMA},
                },
                "required": ["key", "date", "sections"],
            },
        },
        "weekly": {"type": "array", "items": _SECTION_SCHEMA},
    },
    "required": ["days", "weekly"],
}


def parse_with_gemini(caf: dict, img_bytes: bytes) -> tuple[dict | None, str]:
    """成功時 (parsed_dict, model_name)、失敗時 (None, 理由)"""
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY 未設定"
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        return None, f"google-genai 未インストール: {exc}"

    # gemini-flash-latest などの別名は v1beta にしか無いので明示する
    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1beta", timeout=GEMINI_TIMEOUT_MS),
    )
    parts = [types.Part.from_bytes(data=img_bytes, mime_type="image/png"), build_gemini_prompt(caf)]
    def make_config(with_schema: bool):
        kw = {"response_mime_type": "application/json"}
        if with_schema:
            kw["response_json_schema"] = GEMINI_SCHEMA
        # 表の書き起こしに長い思考は不要。思考を減らすと 504（時間切れ）が起きにくく速い
        for thinking in (
            lambda: types.ThinkingConfig(thinking_level="low"),
            lambda: types.ThinkingConfig(thinking_budget=512),
            None,
        ):
            try:
                if thinking is None:
                    return types.GenerateContentConfig(**kw)
                return types.GenerateContentConfig(thinking_config=thinking(), **kw)
            except Exception:
                continue
        return None

    configs = [c for c in (make_config(True), make_config(False)) if c is not None]
    started = time.time()

    reasons = []
    for model in GEMINI_MODELS:
        cfg_i, attempt = 0, 0
        while cfg_i < len(configs):
            if time.time() - started > GEMINI_BUDGET_S:
                reasons.append(f"時間切れ（{GEMINI_BUDGET_S:.0f}秒）")
                return None, " / ".join(reasons)
            t0 = time.time()
            try:
                resp = client.models.generate_content(model=model, contents=parts, config=configs[cfg_i])
                data = json.loads(resp.text)
                if not isinstance(data, dict) or not isinstance(data.get("days"), list) or not data["days"]:
                    raise ValueError("JSONに days がありません")
                print(f"[INFO] Gemini成功 {caf['name']} model={model} ({time.time() - t0:.1f}s)")
                return data, model
            except Exception as exc:
                msg = str(exc)
                short = msg.splitlines()[0][:160] if msg else type(exc).__name__
                print(f"[WARN] Gemini失敗 model={model}: {short}")
                # thinking_level 非対応モデルは 400 になるので、思考設定なしで作り直して再試行
                if "thinking" in msg.lower() and "400" in msg:
                    configs = [types.GenerateContentConfig(**{k: v for k, v in c.model_dump(exclude_none=True).items() if k != "thinking_config"}) for c in configs]
                    continue
                transient = any(k in msg for k in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))
                if transient and attempt == 0:
                    attempt += 1
                    time.sleep(2)
                    continue
                if ("400" in msg or "INVALID_ARGUMENT" in msg or isinstance(exc, ValueError)) and cfg_i + 1 < len(configs):
                    cfg_i += 1  # スキーマ非対応などはスキーマ無しで1回だけ再試行
                    continue
                reasons.append(f"{model}: {short}")
                break  # 404（廃止・存在しない）などは即座に次のモデルへ
    return None, " / ".join(reasons)


def gemini_lines(src: dict | None) -> list[dict] | None:
    if not isinstance((src or {}).get("lines"), list):
        return None
    return [ln for ln in src["lines"] if isinstance(ln, dict) and str(ln.get("text") or "").strip()]


def section_from_gemini(src: dict | None, category: str, measured_indents: list[bool] | None = None) -> dict:
    src = dict(src or {})
    lines = gemini_lines(src)
    if lines is not None:
        # 画像から測った字下げを優先する（行数が合うときだけ。合わなければAIの判定を使う）
        if measured_indents and len(measured_indents) == len(lines):
            lines = [{**ln, "indent": ind} for ln, ind in zip(lines, measured_indents)]
        src.update(lines_to_section(lines))
    return normalize_section(src, category)


REREAD_THRESHOLD = 0.5  # 行の幅のずれ（1行の高さ何個ぶんか）。これを超えた欄は拡大して読み直す
REREAD_MAX_CELLS = 12


def _lines_error(texts: list[str], cell: Cell) -> float:
    """欄の中でいちばん幅が合わない行のずれ（読み直すかどうかの判定用）"""
    return max((width_error(t, ext, cell.unit) for t, ext in zip(texts, cell.line_extents)), default=0.0)


def _lines_error_total(texts: list[str], cell: Cell) -> float:
    """欄の全行のずれの合計（最初の読みと読み直しのどちらを採るかの比較用）"""
    return sum(width_error(t, ext, cell.unit) for t, ext in zip(texts, cell.line_extents))


def verify_by_width(caf: dict, targets: list[tuple[dict, Cell]], img: Image.Image | None) -> None:
    """読み取った文字と、画像で測った行の幅を照らし合わせる。

    AIは「スパイス卍ソース」を「スパイスデミソース」のように、ありそうな言葉へ直して読むことがある。
    文字の幅は種類ごとにほぼ決まっているので、幅が合わない行のある欄だけ拡大して読み直し、
    幅がより合うほうを採用する。targets は (Geminiの欄データ, その欄のセル)。書き換えはその場で行う。
    """
    suspects = []
    for src, cell in targets:
        lines = gemini_lines(src)
        if not lines or len(lines) != len(cell.line_extents):
            continue  # 行数が合わない欄は幅を比べられない
        texts = [str(ln["text"]).strip() for ln in lines]
        err = _lines_error(texts, cell)
        if err > REREAD_THRESHOLD:
            suspects.append((src, cell, lines, texts, err))
    if not suspects or img is None:
        return
    suspects = sorted(suspects, key=lambda x: -x[4])[:REREAD_MAX_CELLS]
    for _src, _cell, _lines, texts, err in suspects:
        print(f"[INFO] 幅が合わない欄を読み直します（ずれ {err:.2f}）: {' / '.join(texts)}")
    rereads = reread_cells_with_gemini(caf, [(cell_image_for_ocr(img, c), len(ls)) for _s, c, ls, _t, _e in suspects])
    if not rereads:
        print("[WARN] 読み直しに失敗したため、最初の読み取りを使います")
        return
    for (src, cell, lines, texts, err), new in zip(suspects, rereads):
        new = [str(t).strip() for t in (new or []) if str(t).strip()]
        if len(new) != len(lines) or new == texts:
            continue
        old_total, new_total = _lines_error_total(texts, cell), _lines_error_total(new, cell)
        if new_total < old_total:
            print(f"[INFO] 読み直しを採用（ずれ合計 {old_total:.2f} → {new_total:.2f}）: {' / '.join(texts)} → {' / '.join(new)}")
            src["lines"] = [{**ln, "text": t} for ln, t in zip(lines, new)]
        else:
            print(f"[INFO] 最初の読み取りのほうが幅に合うため維持: {' / '.join(new)}")


def build_reread_prompt(caf: dict, line_counts: list[int]) -> str:
    counts = "、".join(f"{i + 1}枚目は{n}行" for i, n in enumerate(line_counts))
    return f"""大学食堂「{caf['name']}」の献立表から、欄を{len(line_counts)}個切り出して拡大した画像です（フォントは創英角ポップ体）。
各画像の文字を、上から1行ずつ、見えたとおり1文字ずつ書き起こしてください。

- 行数は {counts}。
- 料理名としてありそうな言葉に直さない。読みやすく整えたり、言葉を足したり省いたりもしない。
- 「卍」「★」「♪」のような記号や、料理名には珍しい字が入っていることがある。その場合もそのまま書く。
- 漢字・カタカナは日本語の表記で（簡体字にしない）。行頭の空白は含めない。
- 出力は {{"cells":[{{"lines":["1行目","2行目"]}}, ...]}} の形で、画像の順に{len(line_counts)}個。
"""


REREAD_SCHEMA = {
    "type": "object",
    "properties": {
        "cells": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"lines": {"type": "array", "items": {"type": "string"}}},
                "required": ["lines"],
            },
        }
    },
    "required": ["cells"],
}


def reread_cells_with_gemini(caf: dict, crops: list[tuple[Image.Image, int]]) -> list[list[str]] | None:
    """切り出した欄の画像を Gemini でまとめて読み直す。失敗したら None"""
    if not GEMINI_API_KEY or not crops:
        return None
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        return None
    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1beta", timeout=GEMINI_TIMEOUT_MS),
    )
    parts = []
    for i, (im, _n) in enumerate(crops):
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        parts += [f"{i + 1}枚目", types.Part.from_bytes(data=buf.getvalue(), mime_type="image/png")]
    parts.append(build_reread_prompt(caf, [n for _im, n in crops]))
    kw = {"response_mime_type": "application/json", "response_json_schema": REREAD_SCHEMA}
    try:
        cfg = types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level="low"), **kw)
    except Exception:
        cfg = types.GenerateContentConfig(**kw)
    for model in GEMINI_MODELS:
        try:
            resp = client.models.generate_content(model=model, contents=parts, config=cfg)
            cells = json.loads(resp.text).get("cells")
            if isinstance(cells, list) and len(cells) == len(crops):
                return [c.get("lines") if isinstance(c, dict) and isinstance(c.get("lines"), list) else [] for c in cells]
            raise ValueError("欄の数が合いません")
        except Exception as exc:
            msg = str(exc).splitlines()[0][:160] if str(exc) else type(exc).__name__
            print(f"[WARN] 読み直し失敗 model={model}: {msg}")
    return None


def assemble_from_gemini(caf: dict, data: dict, grid: MenuGrid, today: date, img: Image.Image | None = None) -> dict:
    fallback_dates = week_dates(today)
    by_key = {str(d.get("key")): d for d in data.get("days", []) if isinstance(d, dict)}

    def pick(srcs: list[dict], cat: str, i: int) -> dict | None:
        match = next((s for s in srcs if str(s.get("category", "")).strip() == cat), None)
        if match is None and i < len(srcs):
            match = srcs[i]
        return match

    # まず各欄の読み取り結果とセルを対応づけ、文字の幅で読み違いを確かめる
    day_matches: dict[str, list[dict | None]] = {}
    targets: list[tuple[dict, Cell]] = []
    for key in DAY_KEYS:
        src_secs = [s for s in (by_key.get(key, {}).get("sections") or []) if isinstance(s, dict)]
        day_matches[key] = [pick(src_secs, cat, ri) for ri, cat in enumerate(caf["categories"])]
        for ri, m in enumerate(day_matches[key]):
            if m is not None and grid.ok and ri < len(grid.rows) and not grid.rows[ri][key].is_blank:
                targets.append((m, grid.rows[ri][key]))
    weekly_src = [s for s in (data.get("weekly") or []) if isinstance(s, dict)]
    weekly_matches = [pick(weekly_src, cat, i) for i, cat in enumerate(caf["extra_categories"])]
    for i, m in enumerate(weekly_matches):
        if m is not None and i < len(grid.extras) and not grid.extras[i].is_blank:
            targets.append((m, grid.extras[i]))
    verify_by_width(caf, targets, img)

    days = []
    for key in DAY_KEYS:
        secs = []
        for ri, cat in enumerate(caf["categories"]):
            cell = grid.rows[ri][key] if grid.ok and ri < len(grid.rows) else None
            sec = section_from_gemini(day_matches[key][ri], cat, cell.line_indents if cell else None)
            # 罫線検出で「完全な空欄」と分かっている欄は、AIの出力より優先して空にする（幻覚対策）
            if cell is not None and cell.is_blank:
                sec = empty_section(cat)
            secs.append(sec)
        date_str = norm_date(str(by_key.get(key, {}).get("date") or "")) or fallback_dates[key]
        days.append({"key": key, "date": date_str, "sections": secs})

    weekly = []
    for i, cat in enumerate(caf["extra_categories"]):
        sec = section_from_gemini(weekly_matches[i], cat, grid.extras[i].line_indents if i < len(grid.extras) else None)
        if i < len(grid.extras) and grid.extras[i].is_blank:
            sec = empty_section(cat)
        weekly.append(sec)
    return {"days": days, "weekly": weekly}


# ---------------------------------------------------------------------------
# 簡易OCR（フォールバック）
# ---------------------------------------------------------------------------
# 簡体字モデル由来の字形を日本語に戻す（文脈に依らず安全なものだけ）
SIMPLIFIED_TO_JA = str.maketrans({
    "黑": "黒", "贩": "販", "壳": "売", "卖": "売", "调": "週", "鸡": "鶏", "鱼": "魚", "烧": "焼",
    "风": "風", "盐": "塩", "汤": "湯", "饺": "餃", "杂": "雑", "酱": "醤", "肠": "腸", "猪": "豚",
    "饭": "飯", "锅": "鍋", "铁": "鉄", "边": "辺", "时": "時", "图": "図",
})
REPLACE_MAP = {
    "加以重": "カツ重", "黒胡椒加弓": "黒胡椒からあげ", "琉球木一": "琉球ポーク", "人定食": "おでん定食", "温宝": "温玉", "甘亏夕": "サラダ", "廿亏夕": "サラダ", "三二小么": "ミニオムレツ",
}


class LocalOCR:
    """rapidocr(v3, PP-OCRv5: 日本語対応) を優先し、使えなければ既定モデル → 旧 rapidocr_onnxruntime の順に使う。

    rapidocr はモデルを初回の読み取り時に読み込むため、設定ミスが後から例外になる。
    read_lines() 側で捕まえて既定モデルに切り替え、ワークフロー全体は止めない。
    """

    def __init__(self) -> None:
        self.engine = None
        self.kind = "none"
        self._factory = None
        try:
            from rapidocr import RapidOCR  # type: ignore

            def v5():
                import rapidocr as ro  # type: ignore
                from rapidocr.utils import typings as ty  # type: ignore

                LangDet = getattr(ro, "LangDet", None) or ty.LangDet
                LangRec = getattr(ro, "LangRec", None) or ty.LangRec
                ModelType = getattr(ro, "ModelType", None) or ty.ModelType
                OCRVersion = getattr(ro, "OCRVersion", None) or ty.OCRVersion

                return RapidOCR(params={
                    "Det.ocr_version": OCRVersion.PPOCRV5,
                    "Det.lang_type": LangDet.CH,
                    "Det.model_type": ModelType.MOBILE,
                    "Rec.ocr_version": OCRVersion.PPOCRV5,
                    "Rec.lang_type": LangRec.CH,  # PP-OCRv5 の ch モデルは日本語も学習済み
                    "Rec.model_type": ModelType.MOBILE,
                })

            self._fallbacks = [("rapidocr-ppocrv5", v5), ("rapidocr-default", lambda: RapidOCR())]
        except ImportError:
            def legacy():
                from rapidocr_onnxruntime import RapidOCR  # type: ignore

                return RapidOCR()

            self._fallbacks = [("rapidocr_onnxruntime", legacy)]
        self._next_engine()

    def _next_engine(self) -> bool:
        while self._fallbacks:
            kind, factory = self._fallbacks.pop(0)
            try:
                self.engine = factory()
                self.kind = kind
                print(f"[INFO] OCRエンジン: {kind}")
                return True
            except Exception as exc:
                print(f"[WARN] OCRエンジン {kind} を初期化できません: {exc}")
        self.engine = None
        self.kind = "none"
        print("[WARN] 使えるOCRエンジンがありません")
        return False

    def _run(self, arr):
        while self.engine is not None:
            try:
                return self.engine(arr)
            except Exception as exc:
                print(f"[WARN] OCRエンジン {self.kind} の実行に失敗、次の候補に切り替えます: {exc}")
                self._next_engine()
        return None

    def read_lines(self, img: Image.Image) -> list[tuple[float, float, float, str, float]]:
        """(x0, y_center, x1, text, score) のリスト"""
        if self.engine is None:
            return []
        import numpy as np

        arr = np.array(img.convert("RGB"))
        res = self._run(arr)
        if res is None:
            return []
        out = []
        if hasattr(res, "txts"):  # rapidocr v2/v3
            boxes, txts, scores = res.boxes, res.txts, res.scores
            if boxes is None or txts is None:
                return []
            triples = zip(boxes, txts, scores)
        else:  # rapidocr_onnxruntime: (result, elapse)
            result = res[0] if isinstance(res, tuple) else res
            triples = ((r[0], r[1], r[2]) for r in (result or []))
        for box, txt, score in triples:
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            out.append((min(xs), sum(ys) / len(ys), max(xs), str(txt).strip(), float(score)))
        return out


FULLWIDTH_PUNCT = str.maketrans({"(": "（", ")": "）", "&": "＆"})
LABEL_LINE_RE = re.compile(r"^.{0,5}ランチ$")  # 「メガランチ」など、次の料理名にかかる企画名
NOTE_END_RE = re.compile(r"(す|ん|。|！|!|）|\))$")  # 注意書きの文の終わり
# 欄の幅で折り返された文の残り（「休止致し／ます」の「ます」）。直前の行につなげる
SENTENCE_TAIL_RE = re.compile(r"^(ます|ません|です|でした|ました|す|します|致します|いたします)[。！!]?$")
# 注意書きが「メニューは〜」のように始まるときは、直前の行がその主語（「イベントスパゲティ／メニューは休止致します」）
NOTE_HEAD_RE = re.compile(r"^(メニュー|販売|提供|ご提供|営業)(は|の|を)")


def lines_to_section(lines: list[dict]) -> dict:
    """欄の行（text と字下げ indent）から、料理（items）と注意書き（notes）を組み立てる。

    ルール
      1. 左端から書き始めた行は、新しい1品
      2. 字下げした行・「＆」「（」で始まる行は、直前の行の続き（そのままつなげる）
      3. 「メガランチ」のような企画名だけの行は、次の料理名の前にかかる（半角スペースでつなげる）
      4. 注意書き（「〜致します」「〜出来ません」など）が出てきたら、以降の行は注意書き。
         文が終わるまでの行は1文につなげる（「11時半より販売／致します」→ 1文）
         「ます」だけの行のような、折り返された文の残りも直前の行につなげる。
         注意書きが「メニューは〜」で始まるときは、直前の1行がその主語なので注意書きに含める
    """
    items: list[str] = []
    item_lines: list[int] = []  # 各品が何行からできているか
    notes: list[str] = []
    in_notes = False
    for ln in lines:
        # 読み取るたびに全角・半角がぶれないよう、かっこと「＆」は全角にそろえる
        text = str(ln.get("text") or "").strip().strip("　").translate(FULLWIDTH_PUNCT)
        if not text:
            continue
        indent = bool(ln.get("indent"))
        if in_notes:
            if notes and (not NOTE_END_RE.search(notes[-1]) or SENTENCE_TAIL_RE.match(text)):
                notes[-1] += text
            else:
                notes.append(text)
            continue
        if items and (indent or text[0] in "（(＆&" or SENTENCE_TAIL_RE.match(text)):
            items[-1] += text
            item_lines[-1] += 1
        elif items and LABEL_LINE_RE.match(items[-1]):
            items[-1] += " " + text
            item_lines[-1] += 1
        else:
            items.append(text)
            item_lines.append(1)
        if NOTE_RE.search(items[-1]):
            note = items.pop()
            item_lines.pop()
            # 「イベントスパゲティ／メニューは休止致し／ます」→ 1行前も注意書きの一部
            if NOTE_HEAD_RE.match(note) and len(items) >= 2 and item_lines[-1] == 1:
                note = items.pop() + note
                item_lines.pop()
            notes.append(note)
            in_notes = True
    return {"items": items, "notes": notes}


def ocr_lines_with_indent(lines: list[tuple[float, float, float, str, float]], cell_w: float) -> list[dict]:
    """OCR結果を上から並べ、欄の左端からの字下げを判定して lines_to_section 用の形にする"""
    lines = [l for l in lines if l[3] and l[4] >= 0.45]
    if not lines:
        return []
    lines.sort(key=lambda l: l[1])
    left = min(l[0] for l in lines)
    return [{"text": txt, "indent": (x0 - left) > cell_w * 0.06} for x0, _yc, _x1, txt, _s in lines]


def clean_ocr_text(s: str) -> str:
    s = s.translate(SIMPLIFIED_TO_JA)
    for bad, good in REPLACE_MAP.items():
        s = s.replace(bad, good)
    s = s.replace("(", "（").replace(")", "）").replace("&", "＆")
    return s.strip(" 　・.,")


def load_dish_dictionary() -> list[str]:
    try:
        with open(DISHES_PATH, encoding="utf-8") as f:
            return list(json.load(f).get("dishes", []))
    except Exception:
        return []


def save_dish_dictionary(names: list[str]) -> None:
    current = load_dish_dictionary()
    merged = sorted(set(current) | {n for n in names if 2 <= len(n) <= 40})
    if merged != sorted(current):
        with open(DISHES_PATH, "w", encoding="utf-8") as f:
            json.dump({"dishes": merged}, f, ensure_ascii=False, indent=2)
        print(f"[INFO] 料理名辞書を更新: {len(current)} → {len(merged)} 件")


def correct_with_dictionary(s: str, dictionary: list[str]) -> str:
    """過去にGeminiで正しく読めた料理名と似ていれば、そちらに寄せる"""
    if not dictionary or len(s) < 2:
        return s
    best, best_r = s, 0.0
    for cand in dictionary:
        if abs(len(cand) - len(s)) > max(3, len(cand) // 2):
            continue
        r = difflib.SequenceMatcher(None, s, cand).ratio()
        if r > best_r:
            best, best_r = cand, r
    return best if best_r >= 0.62 else s


def ocr_cell(ocr: LocalOCR, img: Image.Image, cell: Cell, category: str, dictionary: list[str]) -> dict:
    if cell.is_blank:
        return empty_section(category)
    pre = cell_image_for_ocr(img, cell)
    raw = ocr_lines_with_indent(ocr.read_lines(pre), pre.width)
    lines = []
    for ln in raw:
        t = clean_ocr_text(ln["text"])
        if not t or re.fullmatch(r"[\W\d_a-zA-Z]{1,2}", t):
            continue
        lines.append({"text": t, "indent": ln["indent"]})
    built = lines_to_section(lines)
    built["items"] = [correct_with_dictionary(t, dictionary) for t in built["items"]]
    return normalize_section(built, category)


def ocr_header_dates(ocr: LocalOCR, img: Image.Image, grid: MenuGrid) -> dict[str, str]:
    """表の最上段（日付行）をOCRして '11/26' 形式に"""
    out: dict[str, str] = {}
    if not grid.ok:
        return out
    h = grid.height
    for key, cell in grid.rows[0].items():
        box = (cell.x0, max(0, cell.y0 - int(h * 0.034)), cell.x1, cell.y0 - 2)
        crop = img.crop(box).convert("L")
        crop = crop.resize((crop.width * 3, crop.height * 3), Image.Resampling.LANCZOS)
        text = "".join(l[3] for l in ocr.read_lines(crop))
        m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
        if m:
            out[key] = f"{int(m.group(1))}/{int(m.group(2))}"
    return out


def parse_with_local_ocr(caf: dict, img: Image.Image, grid: MenuGrid, ocr: LocalOCR, today: date) -> dict:
    dictionary = load_dish_dictionary()
    dates = {**week_dates(today), **ocr_header_dates(ocr, img, grid)}
    days = []
    for key in DAY_KEYS:
        secs = []
        for ri, cat in enumerate(caf["categories"]):
            if ri < len(grid.rows):
                secs.append(ocr_cell(ocr, img, grid.rows[ri][key], cat, dictionary))
            else:
                secs.append(empty_section(cat))
        days.append({"key": key, "date": dates[key], "sections": secs})
    weekly = [
        ocr_cell(ocr, img, grid.extras[i], cat, dictionary) if i < len(grid.extras) else empty_section(cat)
        for i, cat in enumerate(caf["extra_categories"])
    ]
    return {"days": days, "weekly": weekly}


# ---------------------------------------------------------------------------
# 取得・キャッシュ
# ---------------------------------------------------------------------------
def load_previous(path: str = MENU_PATH) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {c["id"]: c for c in data.get("cafeterias", []) if c.get("id")}
    except Exception:
        return {}


def get_image_bytes(caf: dict, local_dir: str | None) -> bytes:
    if local_dir:
        with open(os.path.join(local_dir, caf["local_name"]), "rb") as f:
            return f.read()
    r = requests.get(caf["image_url"], headers=HEADERS, timeout=15)
    r.raise_for_status()
    return r.content


WEEK_KEYS = ("week_start", "image_hash", "method", "model", "parser_version", "parsed_at", "days", "weekly")


def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def infer_week_start(days: list[dict], today: date) -> date | None:
    """各日の 'M/D' から、その表の週の月曜日を求める（年は今日にいちばん近いものを採用）"""
    for i, day in enumerate(days or []):
        m = re.fullmatch(r"(\d{1,2})/(\d{1,2})", str(day.get("date") or ""))
        if not m:
            continue
        mon, dd = int(m.group(1)), int(m.group(2))
        cands = []
        for y in (today.year - 1, today.year, today.year + 1):
            try:
                cands.append(date(y, mon, dd))
            except ValueError:
                pass
        if not cands:
            continue
        d = min(cands, key=lambda c: abs((c - today).days))
        return monday_of(d)
    return None


def week_slot(src: dict | None, today: date) -> dict | None:
    """menu.json の食堂データ（または next_week）から週データだけを取り出す"""
    if not src or not src.get("days"):
        return None
    slot = {k: src.get(k) for k in WEEK_KEYS}
    ws = slot.get("week_start")
    try:
        slot["week_start"] = date.fromisoformat(ws) if ws else infer_week_start(slot["days"], today)
    except ValueError:
        slot["week_start"] = infer_week_start(slot["days"], today)
    return slot


def parse_sheet(caf: dict, today: date, prev_caf: dict, ocr_holder: dict, local_dir: str | None) -> tuple[dict | None, bytes, str | None]:
    """献立表画像を取得・解析して (週データ, 今日の列の原本画像, エラー) を返す。

    週データは画像ハッシュが同じなら前回の結果（今週分・来週分どちらでも）を再利用する。
    """
    try:
        img_bytes = get_image_bytes(caf, local_dir)
    except Exception as exc:
        print(f"[WARN] 画像取得失敗 {caf['name']}: {exc}")
        return None, b"", f"画像取得失敗: {exc}"

    img_hash = hashlib.sha256(img_bytes).hexdigest()
    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    grid = detect_grid(img)
    print(f"[INFO] {caf['name']}: 区分行 {len(grid.rows)} / 追加枠 {len(grid.extras)} を検出")

    today_key = WEEKDAY_MAP[today.weekday()]
    today_cells: list[Cell] = []
    if today_key in DAY_KEYS and grid.rows:
        today_cells = [r[today_key] for r in grid.rows] + list(grid.extras[: len(caf["extra_categories"])])
    crop_png = stitch_cells(img, today_cells) if today_cells else b""

    force = bool(os.environ.get("FORCE_REPARSE"))
    cached = None
    for cand in (prev_caf, (prev_caf or {}).get("next_week")):
        if cand and cand.get("image_hash") == img_hash and cand.get("parser_version") == PARSER_VERSION and cand.get("days"):
            cached = week_slot(cand, today)
            break
    if cached and not force and cached.get("method") == "gemini":
        print(f"[INFO] キャッシュ再利用 {caf['name']}（Gemini解析済み・画像変更なし）")
        return cached, crop_png, None

    error = None
    data, info = parse_with_gemini(caf, img_bytes)
    if data:
        parsed = assemble_from_gemini(caf, data, grid, today, img)
        method, model = "gemini", info
        save_dish_dictionary([i for d in parsed["days"] for s in d["sections"] for i in s["items"]]
                             + [i for s in parsed["weekly"] for i in s["items"]])
    else:
        error = f"Gemini不可: {info}"
        if cached and not force and cached.get("method") == "local_ocr":
            print(f"[INFO] 簡易OCR結果のキャッシュを再利用 {caf['name']}")
            return cached, crop_png, error
        if "ocr" not in ocr_holder:
            ocr_holder["ocr"] = LocalOCR()
        parsed = parse_with_local_ocr(caf, img, grid, ocr_holder["ocr"], today)
        method, model = ("local_ocr" if ocr_holder["ocr"].engine else "none"), None

    sheet = {
        "image_hash": img_hash,
        "method": method,
        "model": model,
        "parser_version": PARSER_VERSION,
        "parsed_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "days": parsed["days"],
        "weekly": parsed["weekly"],
    }
    sheet["week_start"] = infer_week_start(sheet["days"], today)
    return sheet, crop_png, error


def place_weeks(caf: dict, sheet: dict | None, crop: bytes, prev_caf: dict, today: date, error: str | None) -> tuple[dict, bytes]:
    """新しく読んだ表を「今週」「来週」に振り分ける。

    金曜などに来週分の表が掲載されても、今週分は前回の結果を使い続ける。
    """
    this_mon = monday_of(today)
    prev_cur = week_slot(prev_caf, today)
    prev_next = week_slot((prev_caf or {}).get("next_week"), today)

    fresh_ws = sheet.get("week_start") if sheet else None
    if sheet and fresh_ws is None:
        sheet["week_start"] = fresh_ws = this_mon  # 日付が読めなかった表は今週分とみなす

    current = nxt = None
    current_is_fresh = False
    # 今週分: 新しい表 → 前回の来週分（月曜に繰り上げ）→ 前回の今週分 の順で探す
    for cand, fresh in ((sheet, True), (prev_next, False), (prev_cur, False)):
        if cand and cand["week_start"] == this_mon:
            current, current_is_fresh = cand, fresh
            break
    # 来週分
    for cand in (sheet, prev_next, prev_cur):
        if cand and cand["week_start"] and cand["week_start"] > this_mon:
            nxt = cand
            break

    status = "ok"
    if current is None:
        older = [c for c in (sheet, prev_cur) if c and c["week_start"] and c["week_start"] < this_mon]
        if older and not nxt and older[0]["week_start"] == this_mon - timedelta(days=7):
            current, current_is_fresh = older[0], older[0] is sheet
            status = "stale"  # 献立表が今週分に更新されていない（先週分のまま）
        elif older and not nxt:
            status = "outdated"  # 2週間以上前の表のまま。古すぎるので今日のメニューとしては使わない
        else:
            status = "missing"  # 来週分に差し替わっていて今週分が無い
    if status == "ok" and current and sheet and current is not sheet and nxt is sheet:
        print(f"[INFO] {caf['name']}: 来週分の献立表を検出（{fresh_ws}〜）。今週分は前回の結果を使用")

    def dump(slot: dict | None) -> dict | None:
        if not slot:
            return None
        out = dict(slot)
        out["week_start"] = slot["week_start"].isoformat() if slot.get("week_start") else None
        return out

    result = {
        "id": caf["id"],
        "name": caf["name"],
        "short": caf["short"],
        "source_url": caf["source_url"],
        "image_url": caf["image_url"],
        "error": error,
        "closed_days": caf.get("closed_days", []),
        "week_status": status,
        "stale": status == "stale",
        **(dump(current) or {k: None for k in WEEK_KEYS}),
        "next_week": dump(nxt),
    }
    result["days"] = result.get("days") or []
    result["weekly"] = result.get("weekly") or []
    return result, (crop if current_is_fresh else b"")


# ---------------------------------------------------------------------------
# 休業期間（closures.json）
# ---------------------------------------------------------------------------
def load_closures() -> list[dict]:
    """closures.json の休業期間。書き方が間違っている期間は無視する

    {"closures": [{"from": "2026-12-27", "to": "2027-01-03", "name": "年末年始休業"}]}
    "cafeterias": ["cafeteria2"] を付けると、その食堂だけの休業になる（省略すると両方）
    """
    try:
        with open(CLOSURES_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as exc:
        print(f"[WARN] {CLOSURES_PATH} を読めません（JSONの書き方を確認してください）: {exc}")
        return []
    out = []
    for c in (raw.get("closures") if isinstance(raw, dict) else raw) or []:
        try:
            start, end = date.fromisoformat(str(c["from"])), date.fromisoformat(str(c["to"]))
        except Exception:
            print(f"[WARN] 休業期間の日付を読めません: {c}")
            continue
        cafs = c.get("cafeterias") or []
        ids = [x["id"] for x in CAFETERIAS if not cafs or x["id"] in cafs or x["name"] in cafs or x["short"] in cafs]
        out.append({"from": start, "to": end, "name": str(c.get("name") or "休業"), "cafeterias": ids})
    return out


def closure_for(closures: list[dict], day: date, caf_id: str) -> dict | None:
    return next((c for c in closures if c["from"] <= day <= c["to"] and caf_id in c["cafeterias"]), None)


def day_is_closed(secs: list[dict]) -> bool:
    """献立表の欄に「休業日」と書かれた日（年始の休業など）。

    以前の読み取りで「休業日」が料理名として保存されている場合も休業日とみなす（画像が同じ間は読み直さないため）
    """
    return any(s.get("status") in DAY_CLOSED_STATUSES or (s.get("items") or []) in (["休業日"], ["休業"]) for s in secs)


# ---------------------------------------------------------------------------
# 当日変更（overrides.json）
# ---------------------------------------------------------------------------
def load_overrides() -> list[dict]:
    try:
        with open(OVERRIDES_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as exc:
        print(f"[WARN] {OVERRIDES_PATH} を読めません（JSONの書き方を確認してください）: {exc}")
        return []
    changes = data.get("changes", []) if isinstance(data, dict) else data
    return [c for c in changes if isinstance(c, dict)]


def parse_change_date(value) -> date | None:
    m = re.fullmatch(r"\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*", str(value or ""))
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    except ValueError:
        return None


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def find_cafeteria(cafeterias: list[dict], key: str) -> dict | None:
    """id・正式名・略称のどれでも、部分一致でも見つける（"トレビ" でも "cafeteria2" でも可）"""
    k = _squash(key)
    if not k:
        return None
    for c in cafeterias:
        for name in (c["id"], c["name"], c.get("short", "")):
            n = _squash(name)
            if n and (k == n or k in n):
                return c
    return None


def change_id(ch: dict, d: date) -> str:
    return "|".join([
        d.isoformat(), _squash(ch.get("cafeteria")), _squash(ch.get("category")),
        "/".join(str(i) for i in ch.get("items") or []), str(ch.get("status") or ""),
    ])


def _all_sections(caf: dict):
    for slot in (caf, caf.get("next_week")):
        if not slot:
            continue
        for day in slot.get("days") or []:
            yield from day.get("sections") or []
        yield from slot.get("weekly") or []


def same_target(a: dict, b: dict) -> bool:
    """同じ日・同じ食堂・同じ区分の変更か（書き方の揺れは吸収する）"""
    da, db = parse_change_date(a.get("date")), parse_change_date(b.get("date"))
    ca, cb = find_cafeteria(CAFETERIAS, a.get("cafeteria")), find_cafeteria(CAFETERIAS, b.get("cafeteria"))
    return bool(da and da == db and ca and cb and ca["id"] == cb["id"]
                and _squash(a.get("category")) == _squash(b.get("category")))


def apply_change_request(raw: str) -> tuple[str, list[dict]]:
    """Discord の /当日変更 から届いた登録・取り消しを overrides.json に反映する。

    戻り値: (動作 "add" / "remove", 取り消した変更の一覧)
    """
    req = json.loads(raw)
    action = req.get("action", "add")
    change = {k: v for k, v in req.items() if k != "action" and v not in (None, "", [])}
    try:
        with open(OVERRIDES_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {"changes": []}
    if not isinstance(data, dict):
        data = {"changes": data if isinstance(data, list) else []}
    changes = [c for c in data.get("changes", []) if isinstance(c, dict)]
    removed = [c for c in changes if same_target(c, change)]
    changes = [c for c in changes if not same_target(c, change)]
    if action == "add":
        changes.append(change)
        print(f"[INFO] 当日変更を登録: {change}")
    else:
        print(f"[INFO] 当日変更を取り消し: {change}（{len(removed)} 件）")
    data["changes"] = changes
    with open(OVERRIDES_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return action, removed


def restore_overrides(cafeterias: list[dict]) -> None:
    """前回反映した変更を元に戻す（overrides.json から消された変更も元に戻るように、毎回やり直す）"""
    for caf in cafeterias:
        for sec in _all_sections(caf):
            ch = sec.get("changed")
            if ch and isinstance(ch.get("original"), dict):
                original = ch["original"]
                sec.clear()
                sec.update(original)


def apply_overrides(cafeterias: list[dict], changes: list[dict]) -> list[dict]:
    """当日変更をメニューに反映し、反映した変更の一覧（id・日付・食堂）を返す"""
    applied = []
    for ch in changes:
        label = f"{ch.get('date')} {ch.get('cafeteria')} {ch.get('category')}"
        d = parse_change_date(ch.get("date"))
        if not d:
            print(f"[WARN] 当日変更の日付が読めません（2026-12-01 の形式で）: {label}")
            continue
        caf = find_cafeteria(cafeterias, ch.get("cafeteria"))
        if not caf:
            print(f"[WARN] 当日変更の食堂名が見つかりません: {label}")
            continue
        mon = monday_of(d).isoformat()
        slot = next((s for s in (caf, caf.get("next_week")) if s and s.get("week_start") == mon), None)
        if not slot:
            print(f"[INFO] 当日変更をスキップ（その週の献立がありません）: {label}")
            continue
        key = WEEKDAY_MAP[d.weekday()]
        day = next((x for x in slot.get("days") or [] if x["key"] == key), None)
        candidates = list(day["sections"] if day else []) + list(slot.get("weekly") or [])
        cat = _squash(ch.get("category"))
        sec = next((x for x in candidates if _squash(x["category"]) == cat), None) or next(
            (x for x in candidates if cat and (cat in _squash(x["category"]) or _squash(x["category"]) in cat)), None
        )
        if not sec:
            print(f"[WARN] 当日変更の区分名が見つかりません: {label}")
            continue

        original = copy.deepcopy(sec)
        items = [str(i).strip() for i in ch.get("items") or [] if str(i).strip()]
        status = str(ch.get("status") or "").strip() or None
        kcal = ch.get("kcal")
        try:
            kcal = int(str(kcal).replace(",", "")) if kcal not in (None, "") else None
        except ValueError:
            kcal = None
        has_allergens = "allergens" in ch  # 書いていなければ「未確認」として表示する
        sec.update({
            "items": items,
            "status": None if items else status,
            "notes": [str(n).strip() for n in ch.get("notes") or [] if str(n).strip()],
            "kcal": kcal,
            "allergens": [str(a).strip() for a in ch.get("allergens") or [] if str(a).strip()],
            "changed": {
                "id": change_id(ch, d),
                "date": d.isoformat(),
                "note": str(ch.get("note") or "").strip(),
                "allergens_unknown": not has_allergens,
                "original": original,
            },
        })
        applied.append({"id": sec["changed"]["id"], "date": d.isoformat(), "cafeteria": caf["id"]})
        print(f"[INFO] 当日変更を反映: {label} → {' / '.join(items) or status}")
    return applied


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------
WARN_MARK = "\u26a0\ufe0e"  # ⚠︎（絵文字ではなく文字として表示させる）


def format_section_value(sec: dict) -> str:
    lines = []
    ch = sec.get("changed")
    if ch:
        orig = ch.get("original") or {}
        before = " ／ ".join(orig.get("items") or []) or orig.get("status") or "（記載なし）"
        lines.append(f"変更前：~~{before}~~")
    if sec["status"]:
        lines.append(f"*本日{sec['status']}*" if not sec["status"].startswith("本日") else f"*{sec['status']}*")
    elif sec["items"]:
        main, *sides = sec["items"]
        lines.append(f"**{main}**")
        if sides:
            lines.append("＋ " + " ・ ".join(sides))
    for n in sec["notes"]:
        lines.append(f"・{n}")
    if ch and ch.get("note"):
        lines.append(f"・{ch['note']}")
    meta = []
    if sec["kcal"]:
        meta.append(f"`{sec['kcal']:,} kcal`")
    if ch and ch.get("allergens_unknown") and not sec["status"]:
        meta.append(f"{WARN_MARK} アレルゲン・カロリー未確認")
    elif sec["allergens"]:
        meta.append(f"{WARN_MARK} " + "・".join(sec["allergens"]))
    if meta:
        lines.append(" ".join(meta))
    return "\n".join(lines)[:1024]


def section_field(sec: dict) -> dict:
    name = f"【{sec['category']}】" + ("　当日変更" if sec.get("changed") else "")
    return {"name": name[:256], "value": format_section_value(sec), "inline": False}


def md(d: date) -> str:
    return f"{d.month}/{d.day}"


def today_sections(caf: dict, today_key: str) -> list[dict]:
    day = next((d for d in caf.get("days") or [] if d["key"] == today_key), None)
    secs = list(day["sections"]) if day else []
    secs += caf.get("weekly") or []
    return [s for s in secs if s["items"] or s["status"] or s.get("changed")]


def build_discord_payload(data: dict, today: date, crops: dict[str, bytes], closures: list[dict] | None = None) -> tuple[dict, list[tuple[str, bytes]]]:
    today_key = WEEKDAY_MAP[today.weekday()]
    date_label = f"{today.month}/{today.day}（{today_key}）"
    embeds, files = [], []
    for caf in data["cafeterias"]:
        secs = today_sections(caf, today_key)
        has_note_only = [s for s in secs if s["notes"] and not s["items"] and not s["status"]]
        embed = {
            "title": f"{caf['name']}",
            "url": caf["image_url"],
            "color": next((c["color"] for c in CAFETERIAS if c["id"] == caf["id"]), 0x64748B),
            "fields": [],
        }
        closure = closure_for(closures or [], today, caf["id"])
        if closure:
            embed["description"] = f"**{date_label}** は{closure['name']}です（{md(closure['from'])}〜{md(closure['to'])}）。"
            embed["footer"] = {"text": "タイトルから献立表を確認できます。"}
            embeds.append(embed)
            continue
        if today_key in caf.get("closed_days", []) or (caf.get("week_status") in ("ok", None) and day_is_closed(secs)):
            embed["description"] = f"**{date_label}** は休業日です。"
            embed["footer"] = {"text": "タイトルから献立表を確認できます。"}
            embeds.append(embed)
            continue
        desc = [f"**{date_label}** のメニュー"]
        if caf.get("week_status") == "stale":
            desc.append(f"{WARN_MARK} 献立表が今週分に更新されていない可能性があります")
        if caf.get("week_status") == "missing":
            desc.append("献立表がすでに来週分に差し替わっていたため、今日のメニューを取得できませんでした。")
            secs = []
        if caf.get("week_status") == "outdated":
            desc.append("献立表がまだ今週分に更新されていないため、今日のメニューを取得できませんでした。")
            secs = []
        embed["description"] = "\n".join(desc)

        serving = [s for s in secs if s["items"] or s.get("changed")]
        if not secs and caf.get("week_status") in ("missing", "outdated"):
            pass
        elif not secs:
            if caf.get("method") == "gemini":
                embed["description"] += "\n\n本日の提供情報はありません。"
            else:
                embed["description"] += "\n\nメニューを読み取れませんでした。下の画像（献立表の今日の欄）をご確認ください。"
        for sec in secs:
            if sec in has_note_only:
                continue
            embed["fields"].append(section_field(sec))
        if secs and not serving:
            embed["description"] += "\n\n本日はすべて休止です。"

        method = caf.get("method")
        attach = DISCORD_ATTACH == "always" or (DISCORD_ATTACH == "fallback" and method != "gemini")
        crop = crops.get(caf["id"])
        if attach and crop:
            fname = f"today_{caf['id']}.png"
            embed["image"] = {"url": f"attachment://{fname}"}
            files.append((fname, crop))
        if caf.get("week_status") == "missing":
            # 公開中の献立表はすでに来週分（今週分の読み取り結果が無い）
            footer = "タイトルから来週の献立表を確認できます。献立表を自動で読み取っています。"
        elif caf.get("week_status") == "outdated":
            footer = "タイトルから献立表を確認できます。"
        elif method == "gemini":
            footer = "タイトルから献立表を確認できます。献立表を自動で読み取っています。"
        else:
            footer = "タイトルから献立表を確認できます。簡易読み取りのため誤字があるかもしれません（下の画像が原本です）。"
        embed["footer"] = {"text": footer}
        embeds.append(embed)

    payload: dict = {"embeds": embeds[:10]}
    if SITE_URL:
        payload["content"] = f"今週の献立: <{SITE_URL}>"
    return payload, files


def build_change_payload(data: dict, today: date, ids: set[str]) -> dict | None:
    """今日の当日変更だけをまとめた「変更のお知らせ」"""
    today_key = WEEKDAY_MAP[today.weekday()]
    date_label = f"{today.month}/{today.day}（{today_key}）"
    embeds = []
    for caf in data["cafeterias"]:
        secs = [s for s in today_sections(caf, today_key) if (s.get("changed") or {}).get("id") in ids]
        if not secs:
            continue
        embeds.append({
            "title": caf["name"],
            "url": caf["image_url"],
            "color": CHANGE_COLOR,
            "description": f"**{date_label}** のメニューが変更されています。",
            "fields": [section_field(s) for s in secs],
            "footer": {"text": "食堂の掲示などをもとに、手動で反映した変更です。"},
        })
    if not embeds:
        return None
    payload: dict = {"content": "**当日変更のお知らせ**", "embeds": embeds}
    if SITE_URL:
        payload["content"] += f"\n今週の献立: <{SITE_URL}>"
    return payload


def build_cancel_payload(data: dict, today: date, removed: list[dict]) -> dict | None:
    """今日の当日変更を取り消したときのお知らせ（元のメニューを載せる）"""
    today_key = WEEKDAY_MAP[today.weekday()]
    date_label = f"{today.month}/{today.day}（{today_key}）"
    embeds = []
    for ch in removed:
        if parse_change_date(ch.get("date")) != today:
            continue
        caf = find_cafeteria(data["cafeterias"], ch.get("cafeteria"))
        if not caf:
            continue
        sec = next((s for s in today_sections(caf, today_key) + [s for d in caf.get("days") or [] if d["key"] == today_key for s in d["sections"]]
                    if _squash(s["category"]) == _squash(ch.get("category"))), None)
        if not sec:
            continue
        embeds.append({
            "title": caf["name"],
            "url": caf["image_url"],
            "color": next((c["color"] for c in CAFETERIAS if c["id"] == caf["id"]), 0x64748B),
            "description": f"**{date_label}** の当日変更を取り消しました。元のメニューは次のとおりです。",
            "fields": [section_field(sec)],
        })
    if not embeds:
        return None
    return {"content": "**当日変更の取り消し**", "embeds": embeds[:10]}


def send_discord(payload: dict, files: list[tuple[str, bytes]]) -> None:
    if not DISCORD_WEBHOOK_URLS:
        print("[INFO] DISCORD_WEBHOOK_URL 未設定のため通知をスキップ")
        return
    failed = 0
    for i, url in enumerate(DISCORD_WEBHOOK_URLS, 1):
        try:
            if files:
                multipart = {f"files[{j}]": (name, blob, "image/png") for j, (name, blob) in enumerate(files)}
                res = requests.post(
                    url, data={"payload_json": json.dumps(payload, ensure_ascii=False)}, files=multipart, timeout=20
                )
            else:
                res = requests.post(url, json=payload, timeout=20)
            res.raise_for_status()
            print(f"[INFO] Discord 通知を送信しました（{i}/{len(DISCORD_WEBHOOK_URLS)}）")
        except Exception as exc:
            failed += 1
            # URLはログに出さない（Webhook URLを知られると誰でも投稿できるため）
            body = getattr(getattr(exc, "response", None), "text", "")[:200]
            print(f"[WARN] Discord 送信失敗（{i}/{len(DISCORD_WEBHOOK_URLS)}）: {type(exc).__name__} {body}")
    if failed == len(DISCORD_WEBHOOK_URLS):
        raise RuntimeError("すべての Discord Webhook への送信に失敗しました")


# ---------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--local-dir", help="画像をURLではなくこのフォルダから読む（1menu.png / 2menu.png）")
    ap.add_argument("--date", help="今日の日付を上書き（YYYY-MM-DD）")
    ap.add_argument("--no-discord", action="store_true")
    ap.add_argument("--discord-preview", help="送信内容をJSONファイルに書き出す")
    ap.add_argument("--save-crops", help="今日の欄の画像を書き出すフォルダ")
    args = ap.parse_args()

    now = datetime.now(JST)
    today = date.fromisoformat(args.date) if args.date else now.date()
    prev = load_previous()
    try:
        with open(MENU_PATH, encoding="utf-8") as f:
            prev_raw = json.load(f)
    except Exception:
        prev_raw = {}
    last_notified = prev_raw.get("last_notified")
    notified_changes: list[str] = list(prev_raw.get("notified_changes") or [])
    # overrides.json を保存したときの実行（または手動で指定）は「変更のお知らせ」だけを送る
    change_only = os.environ.get("GITHUB_EVENT_NAME") == "push" or bool(os.environ.get("CHANGE_NOTICE_ONLY"))
    # Discord の /当日変更 から起動されたとき（ワークフローの入力 change に JSON が入る）
    request_action, removed_changes = None, []
    if os.environ.get("CHANGE_REQUEST"):
        try:
            request_action, removed_changes = apply_change_request(os.environ["CHANGE_REQUEST"])
            change_only = True
        except Exception as exc:
            print(f"[WARN] 当日変更のリクエストを処理できません: {exc}")
    # 本番チャンネルへの送信かどうか（ワークフローが prod / test を渡す）
    to_prod = (os.environ.get("NOTIFY_TARGET") or "prod") == "prod"
    is_schedule = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    ocr_holder: dict = {}

    cafeterias, crops = [], {}
    for caf in CAFETERIAS:
        prev_caf = prev.get(caf["id"]) or {}
        try:
            sheet, crop, err = parse_sheet(caf, today, prev_caf, ocr_holder, args.local_dir)
        except Exception as exc:  # 1食堂の失敗で通知全体を止めない
            import traceback

            traceback.print_exc()
            sheet, crop, err = None, b"", f"処理失敗: {exc}"
        res, crop = place_weeks(caf, sheet, crop, prev_caf, today, err)
        cafeterias.append(res)
        crops[res["id"]] = crop
        if args.save_crops and crop:
            os.makedirs(args.save_crops, exist_ok=True)
            with open(os.path.join(args.save_crops, f"today_{res['id']}.png"), "wb") as f:
                f.write(crop)

    # 当日変更: 前回の反映をいったん戻してから、overrides.json の内容で反映し直す
    restore_overrides(cafeterias)
    applied = apply_overrides(cafeterias, load_overrides())
    today_change_ids = [a["id"] for a in applied if a["date"] == today.isoformat()]

    payload = {
        "schema_version": 2,
        "updated_at": now.strftime("%Y-%m-%d %H:%M"),
        "source_url": PAGE_URL,
        "cafeterias": cafeterias,
        "last_notified": last_notified,  # 本番チャンネルに最後に通知した日（二重通知の防止用）
        "notified_changes": notified_changes[-50:],  # 本番へ通知済みの当日変更（同じ変更を二度送らない）
    }

    def write_menu() -> None:
        with open(MENU_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    write_menu()
    print("[INFO] menu.json を更新しました")

    if today.weekday() == 6:
        print("[INFO] 日曜日のため通知しません")
        return

    # 年末年始などの休業期間（closures.json）は、本番チャンネルへ何も送らない（テスト用チャンネルには送る）
    closures = load_closures()
    closed_now = [closure_for(closures, today, c["id"]) for c in cafeterias]
    if to_prod and all(closed_now):
        c = closed_now[0]
        print(f"[INFO] {c['name']}（{md(c['from'])}〜{md(c['to'])}）のため、本番へは通知しません")
        return

    if change_only and request_action == "remove":
        # 取り消し: 今日の変更をすでに知らせていたら、取り消しも知らせる
        announced = [
            c for c in removed_changes
            if not to_prod or change_id(c, parse_change_date(c.get("date")) or today) in notified_changes
        ]
        cancel_payload = build_cancel_payload(payload, today, announced)
        if cancel_payload and not args.no_discord:
            send_discord(cancel_payload, [])
        if to_prod:
            # 同じ内容をもう一度登録したときに、改めてお知らせが届くようにする
            gone = {change_id(c, parse_change_date(c.get("date")) or today) for c in removed_changes}
            payload["notified_changes"] = [i for i in notified_changes if i not in gone]
            write_menu()
        return

    if change_only:
        # 本番へはまだ送っていない今日の変更だけ。テスト用チャンネルへは毎回送る
        ids = {i for i in today_change_ids if not (to_prod and i in notified_changes)}
        change_payload = build_change_payload(payload, today, ids) if ids else None
        if args.discord_preview:
            with open(args.discord_preview, "w", encoding="utf-8") as f:
                json.dump({"payload": change_payload, "files": []}, f, ensure_ascii=False, indent=2)
        if not change_payload:
            print("[INFO] 送っていない今日の当日変更はありません")
            return
        if args.no_discord:
            return
        send_discord(change_payload, [])
        if to_prod and DISCORD_WEBHOOK_URLS:
            payload["notified_changes"] = (notified_changes + sorted(ids))[-50:]
            write_menu()
        return

    discord_payload, files = build_discord_payload(payload, today, crops, closures)
    if args.discord_preview:
        with open(args.discord_preview, "w", encoding="utf-8") as f:
            json.dump({"payload": discord_payload, "files": [n for n, _ in files]}, f, ensure_ascii=False, indent=2)
    if args.no_discord:
        return
    # Cloudflare Worker からの起動と GitHub の予備の定期実行が両方動いても、本番への通知は1日1回だけ
    skip_if_notified = is_schedule or bool(os.environ.get("SKIP_IF_NOTIFIED"))
    if skip_if_notified and last_notified == today.isoformat():
        print("[INFO] 今日はすでに本番へ通知済みのため送信しません")
        return
    # 自動実行が大きく遅れて届いた（日付をまたいで深夜に動いた など）ときは、サイトの更新だけで通知しない
    now_hour = datetime.now(JST).hour
    if skip_if_notified and not args.date and not (AUTO_NOTIFY_HOURS[0] <= now_hour < AUTO_NOTIFY_HOURS[1]):
        print(f"[INFO] 自動実行が通知の時間帯（{AUTO_NOTIFY_HOURS[0]}〜{AUTO_NOTIFY_HOURS[1]}時）の外で動いたため送信しません")
        return
    send_discord(discord_payload, files)
    if to_prod and DISCORD_WEBHOOK_URLS:
        payload["last_notified"] = today.isoformat()
        # 朝の通知に含めた当日変更は、あとで「変更のお知らせ」として重ねて送らない
        payload["notified_changes"] = (notified_changes + [i for i in today_change_ids if i not in notified_changes])[-50:]
        write_menu()


if __name__ == "__main__":
    main()
