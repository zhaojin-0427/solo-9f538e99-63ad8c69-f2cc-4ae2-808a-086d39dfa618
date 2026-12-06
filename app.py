"""双语读本交印前校样分组台（Flask + SQLite）。

核心约定
--------
* 两份稿子按“一行一段”解析；分组用 1 基段号区间保存。
* 每组有 rev：拆组、并组都会让 rev+1；该组的旧确认只留作历史，不能算数。
* 任何写操作都带 base_rev（页面打开时看到的版本），在 BEGIN IMMEDIATE 事务内校验；
  不一致就不执行，把“被挡下的草稿”和冲突记录写进 SQLite，其他组不受影响。
* 打印接口服务端复核：两栏每段恰好入一组、两栏顺序不乱、每组在当前 rev 已确认。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from flask import (
    Blueprint,
    Flask,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "proofread.sqlite3")

ACTION_LABELS = {
    "confirm": "确认核对",
    "unconfirm": "撤销确认",
    "split": "拆组",
    "merge": "并组",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ordinal    INTEGER NOT NULL,
    left_start INTEGER,
    left_end   INTEGER,
    right_start INTEGER,
    right_end  INTEGER,
    rev        INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS confirmations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   INTEGER NOT NULL,
    rev        INTEGER NOT NULL,
    user       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked    INTEGER NOT NULL DEFAULT 0,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_confirm_group ON confirmations(group_id, rev);
CREATE TABLE IF NOT EXISTS drafts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   INTEGER,
    base_rev   INTEGER,
    user       TEXT NOT NULL,
    action     TEXT NOT NULL,
    payload    TEXT NOT NULL,
    reason     TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conflicts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id   INTEGER NOT NULL,
    group_id   INTEGER,
    user       TEXT NOT NULL,
    action     TEXT NOT NULL,
    base_rev   INTEGER,
    current_rev INTEGER,
    reason     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved   INTEGER NOT NULL DEFAULT 0
);
"""


# --------------------------------------------------------------------------- 基本工具
def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_paragraphs(raw: str) -> list[str]:
    """一行一段；纯空白行忽略，段内空白保留，首尾去空白。"""
    raw = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    return [line.strip() for line in raw.split("\n") if line.strip()]


def digest(paragraphs: list[str]) -> str:
    return hashlib.sha256("\n".join(paragraphs).encode("utf-8")).hexdigest()[:16]


def open_connection(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(path: str) -> None:
    conn = open_connection(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = open_connection(current_app.config["DB_PATH"])
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


@contextmanager
def write_tx(db: sqlite3.Connection):
    """IMMEDIATE 事务：拿到写锁后再读版本，避免两人同时改同一组时的竞态。"""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        db.rollback()
        raise
    else:
        db.commit()


# --------------------------------------------------------------------------- 读取
def meta_get(db: sqlite3.Connection, key: str, default: str = "") -> str:
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def get_texts(db: sqlite3.Connection) -> tuple[list[str], list[str]]:
    return (
        parse_paragraphs(meta_get(db, "left_raw")),
        parse_paragraphs(meta_get(db, "right_raw")),
    )


def row_to_group(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "ordinal": row["ordinal"],
        "rev": row["rev"],
        "left_start": row["left_start"],
        "left_end": row["left_end"],
        "right_start": row["right_start"],
        "right_end": row["right_end"],
    }


def list_groups(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute("SELECT * FROM groups ORDER BY ordinal, id").fetchall()
    return [row_to_group(r) for r in rows]


def fetch_group(db: sqlite3.Connection, group_id: int) -> dict | None:
    row = db.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
    return row_to_group(row) if row else None


def current_confirmation(db: sqlite3.Connection, group_id: int, rev: int) -> dict | None:
    row = db.execute(
        "SELECT * FROM confirmations WHERE group_id=? AND rev=? AND revoked=0 "
        "ORDER BY id DESC LIMIT 1",
        (group_id, rev),
    ).fetchone()
    return dict(row) if row else None


def last_confirmation(db: sqlite3.Connection, group_id: int, rev: int) -> dict | None:
    row = db.execute(
        "SELECT * FROM confirmations WHERE group_id=? AND rev<>? AND revoked=0 "
        "ORDER BY id DESC LIMIT 1",
        (group_id, rev),
    ).fetchone()
    return dict(row) if row else None


def current_confirmations(db: sqlite3.Connection) -> dict[tuple[int, int], dict]:
    rows = db.execute(
        "SELECT * FROM confirmations WHERE revoked=0 ORDER BY id DESC"
    ).fetchall()
    out: dict[tuple[int, int], dict] = {}
    for r in rows:
        out.setdefault((r["group_id"], r["rev"]), dict(r))
    return out


def span_len(start: int | None, end: int | None) -> int:
    if start is None or end is None:
        return 0
    return max(0, end - start + 1)


def side_label(group: dict) -> tuple[str, str]:
    """返回 (代码, 展示标签)：右栏空=省译；左栏空=增补。"""
    has_left = group["left_start"] is not None
    has_right = group["right_start"] is not None
    if has_left and not has_right:
        return "omitted", "省译 · 原稿有此段，译稿留空"
    if has_right and not has_left:
        return "added", "增补 · 译稿多出此段，原稿留空"
    return "paired", ""


# --------------------------------------------------------------------------- 校验
def validate_groups(groups: list[dict], left_total: int, right_total: int) -> list[str]:
    """两栏每段恰好一组、组内连续、跨组按原序、组不空。返回问题列表。"""
    issues: list[str] = []
    if not groups:
        if left_total or right_total:
            issues.append("尚未分组：两栏还有段落没有入组")
        return issues

    for side, total, label in (("left", left_total, "左栏"), ("right", right_total, "右栏")):
        last_end = 0
        covered = 0
        for pos, group in enumerate(groups, start=1):
            start, end = group[side + "_start"], group[side + "_end"]
            if start is None and end is None:
                continue
            if start is None or end is None:
                issues.append(f"第 {pos} 组的{label}区间不完整")
                continue
            if start < 1 or end > total or end < start:
                issues.append(f"第 {pos} 组的{label}区间越界（{start}–{end}）")
                continue
            if start != last_end + 1:
                if start <= last_end:
                    issues.append(f"{label}第 {start} 段重复入组或顺序倒退")
                else:
                    issues.append(f"{label}第 {last_end + 1} 段（至第 {start - 1} 段）未入组")
            covered += end - start + 1
            last_end = max(last_end, end)
        if total and last_end < total:
            issues.append(f"{label}第 {last_end + 1}–{total} 段未入组")
        if total == 0:
            if last_end > 0:
                issues.append(f"{label}没有段落，却有分组引用了段号")

    if not any(g["left_start"] is not None or g["right_start"] is not None for g in groups):
        issues.append("所有组都是空组")

    ordinals = [g["ordinal"] for g in groups]
    if ordinals != list(range(1, len(groups) + 1)):
        issues.append("组序号不连续，请重新整理")

    for pos, group in enumerate(groups, start=1):
        if group["left_start"] is None and group["right_start"] is None:
            issues.append(f"第 {pos} 组两栏皆空")
    return issues


def build_state(db: sqlite3.Connection) -> dict:
    left, right = get_texts(db)
    groups = list_groups(db)
    confirms = current_confirmations(db)
    issues = validate_groups(groups, len(left), len(right))

    group_views = []
    left_grouped = 0
    right_grouped = 0
    for group in groups:
        conf = confirms.get((group["id"], group["rev"]))
        hist = None if conf else last_confirmation(db, group["id"], group["rev"])
        if conf:
            status = "confirmed"
        elif hist:
            status = "stale"
        else:
            status = "pending"
        label_code, label_text = side_label(group)
        left_paras = []
        if group["left_start"] is not None and group["left_end"] is not None:
            left_paras = [
                {"n": i, "text": left[i - 1]}
                for i in range(group["left_start"], group["left_end"] + 1)
                if 1 <= i <= len(left)
            ]
            left_grouped += len(left_paras)
        right_paras = []
        if group["right_start"] is not None and group["right_end"] is not None:
            right_paras = [
                {"n": i, "text": right[i - 1]}
                for i in range(group["right_start"], group["right_end"] + 1)
                if 1 <= i <= len(right)
            ]
            right_grouped += len(right_paras)
        group_views.append(
            {
                **group,
                "left_paras": left_paras,
                "right_paras": right_paras,
                "status": status,
                "confirmation": conf,
                "stale_confirmation": hist,
                "side_code": label_code,
                "side_label": label_text,
                "left_len": span_len(group["left_start"], group["left_end"]),
                "right_len": span_len(group["right_start"], group["right_end"]),
            }
        )

    groups_sorted = group_views
    for i, gv in enumerate(groups_sorted):
        gv["next_id"] = groups_sorted[i + 1]["id"] if i + 1 < len(groups_sorted) else None
        gv["next_rev"] = groups_sorted[i + 1]["rev"] if i + 1 < len(groups_sorted) else None

    confirmed_count = sum(1 for gv in group_views if gv["status"] == "confirmed")

    drafts = []
    for row in db.execute(
        "SELECT * FROM drafts WHERE status='pending' ORDER BY id DESC"
    ).fetchall():
        conflict = db.execute(
            "SELECT * FROM conflicts WHERE draft_id=? AND resolved=0 ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        try:
            payload = json.loads(row["payload"])
        except Exception:
            payload = {"raw": row["payload"]}
        drafts.append(
            {
                "id": row["id"],
                "group_id": row["group_id"],
                "base_rev": row["base_rev"],
                "user": row["user"],
                "action": row["action"],
                "action_label": ACTION_LABELS.get(row["action"], row["action"]),
                "payload": payload,
                "payload_text": describe_payload(row["action"], payload),
                "reason": row["reason"],
                "created_at": row["created_at"],
                "conflict": dict(conflict) if conflict else None,
                "group_exists": fetch_group(db, row["group_id"]) is not None if row["group_id"] else False,
                "applyable": row["action"] in ("split", "merge"),
            }
        )

    ready = (
        bool(group_views)
        and not issues
        and confirmed_count == len(group_views)
        and (len(left) > 0 or len(right) > 0)
    )
    blockers = list(issues)
    if group_views and confirmed_count < len(group_views):
        blockers.append(f"尚有 {len(group_views) - confirmed_count} 组未在最新版本确认")
    if not group_views and (left or right):
        blockers.append("尚未分组")

    return {
        "left": left,
        "right": right,
        "left_total": len(left),
        "right_total": len(right),
        "left_grouped": left_grouped,
        "right_grouped": right_grouped,
        "groups": group_views,
        "group_count": len(group_views),
        "confirmed_count": confirmed_count,
        "issues": issues,
        "blockers": blockers,
        "ready": ready,
        "drafts": drafts,
        "has_text": bool(left or right),
        "left_hash": digest(left),
        "right_hash": digest(right),
    }


def describe_payload(action: str, payload: dict) -> str:
    if action == "split":
        cuts = payload.get("cuts", {})
        parts = []
        if cuts.get("left") is not None:
            parts.append(f"左栏从第 {cuts['left']} 段起归后组")
        if cuts.get("right") is not None:
            parts.append(f"右栏从第 {cuts['right']} 段起归后组")
        return "；".join(parts) or "（未填切点）"
    if action == "merge":
        return f"与组 #{payload.get('neighbor_id')}（当时版本 r{payload.get('neighbor_rev')}）合并"
    if action in ("confirm", "unconfirm"):
        return f"组 #{payload.get('group_id')} 在版本 r{payload.get('base_rev')} 的{ACTION_LABELS.get(action, action)}"
    return json.dumps(payload, ensure_ascii=False)


# --------------------------------------------------------------------------- 写操作
def renumber(db: sqlite3.Connection) -> None:
    rows = db.execute("SELECT id FROM groups ORDER BY ordinal, id").fetchall()
    for i, row in enumerate(rows, start=1):
        db.execute("UPDATE groups SET ordinal=? WHERE id=?", (i, row["id"]))


def clear_work(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM groups")
    db.execute("DELETE FROM confirmations")
    db.execute("DELETE FROM drafts")
    db.execute("DELETE FROM conflicts")


def auto_pair(db: sqlite3.Connection, left: list[str], right: list[str]) -> int:
    clear_work(db)
    count = max(len(left), len(right))
    now = utc_now()
    for i in range(count):
        left_span = (i + 1, i + 1) if i < len(left) else (None, None)
        right_span = (i + 1, i + 1) if i < len(right) else (None, None)
        db.execute(
            "INSERT INTO groups(ordinal, left_start, left_end, right_start, right_end, rev, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (i + 1, left_span[0], left_span[1], right_span[0], right_span[1], now, now),
        )
    renumber(db)
    return count


def group_snapshot(group: dict | None) -> dict | None:
    if group is None:
        return None
    return {
        "id": group["id"],
        "ordinal": group["ordinal"],
        "rev": group["rev"],
        "left_start": group["left_start"],
        "left_end": group["left_end"],
        "right_start": group["right_start"],
        "right_end": group["right_end"],
    }


def record_conflict(
    db: sqlite3.Connection,
    *,
    group_id: int | None,
    user: str,
    action: str,
    base_rev: int | None,
    current_rev: int | None,
    reason: str,
    payload: dict,
) -> int:
    now = utc_now()
    full = {"action": action, "base_rev": base_rev, "user": user, "group_id": group_id, **payload}
    cur = db.execute(
        "INSERT INTO drafts(group_id, base_rev, user, action, payload, reason, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (group_id, base_rev, user, action, json.dumps(full, ensure_ascii=False), reason, now, now),
    )
    draft_id = cur.lastrowid
    db.execute(
        "INSERT INTO conflicts(draft_id, group_id, user, action, base_rev, current_rev, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (draft_id, group_id, user, action, base_rev, current_rev, reason, now),
    )
    return draft_id


def compute_split(group: dict, cut_left: int | None, cut_right: int | None) -> tuple[dict, dict]:
    """返回前后两组的段位。

    只接受“向后的切点”：某栏若给切点，前组必须仍留有该栏段落，后组从切点起接续；
    某栏不给切点则整栏留在前组。这样不会把两栏的对应关系拧成交叉（例如前组只剩译稿、
    后组只剩原稿）。至少给一个切点，且两组都不能为空。
    """
    ls, le = group["left_start"], group["left_end"]
    rs, re = group["right_start"], group["right_end"]
    if ls is None and rs is None:
        raise ValueError("空组无法拆分")
    if cut_left is not None and ls is None:
        raise ValueError("左栏为空，不能给左栏切点")
    if cut_right is not None and rs is None:
        raise ValueError("右栏为空，不能给右栏切点")
    if cut_left is None and cut_right is None:
        raise ValueError("至少要给一栏切点，否则拆不出两组")
    if cut_left is not None and not (ls < cut_left <= le):
        raise ValueError(f"左栏切点应在第 {ls + 1}–{le} 段之间（前组需保留左栏段落）")
    if cut_right is not None and not (rs < cut_right <= re):
        raise ValueError(f"右栏切点应在第 {rs + 1}–{re} 段之间（前组需保留右栏段落）")

    before_left = (ls, cut_left - 1) if cut_left is not None else (ls, le)
    after_left = (cut_left, le) if cut_left is not None else (None, None)
    before_right = (rs, cut_right - 1) if cut_right is not None else (rs, re)
    after_right = (cut_right, re) if cut_right is not None else (None, None)

    before = {"left_start": before_left[0], "left_end": before_left[1],
              "right_start": before_right[0], "right_end": before_right[1]}
    after = {"left_start": after_left[0], "left_end": after_left[1],
             "right_start": after_right[0], "right_end": after_right[1]}
    if before["left_start"] is None and before["right_start"] is None:
        raise ValueError("前一组会变成空组")
    if after["left_start"] is None and after["right_start"] is None:
        raise ValueError("后一组会变成空组")
    return before, after


def apply_split(db: sqlite3.Connection, group: dict, cut_left: int | None, cut_right: int | None) -> dict:
    before, after = compute_split(group, cut_left, cut_right)
    now = utc_now()
    db.execute(
        "UPDATE groups SET left_start=?, left_end=?, right_start=?, right_end=?, rev=rev+1, updated_at=? WHERE id=?",
        (before["left_start"], before["left_end"], before["right_start"], before["right_end"], now, group["id"]),
    )
    db.execute("UPDATE groups SET ordinal=ordinal+1 WHERE ordinal>?", (group["ordinal"],))
    cur = db.execute(
        "INSERT INTO groups(ordinal, left_start, left_end, right_start, right_end, rev, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
        (group["ordinal"] + 1, after["left_start"], after["left_end"],
         after["right_start"], after["right_end"], now, now),
    )
    new_id = cur.lastrowid
    renumber(db)
    return {"group_id": group["id"], "new_group_id": new_id, "before": before, "after": after}


def merge_spans(a: dict, b: dict) -> dict:
    def union(sa, ea, sb, eb):
        starts = [x for x in (sa, sb) if x is not None]
        ends = [x for x in (ea, eb) if x is not None]
        if not starts:
            return None, None
        return min(starts), max(ends)

    ls, le = union(a["left_start"], a["left_end"], b["left_start"], b["left_end"])
    rs, re = union(a["right_start"], a["right_end"], b["right_start"], b["right_end"])
    return {"left_start": ls, "left_end": le, "right_start": rs, "right_end": re}


def apply_merge(db: sqlite3.Connection, group: dict, neighbor: dict) -> dict:
    if abs(group["ordinal"] - neighbor["ordinal"]) != 1:
        raise ValueError("只能合并相邻的组")
    spans = merge_spans(group, neighbor)
    now = utc_now()
    db.execute(
        "UPDATE groups SET left_start=?, left_end=?, right_start=?, right_end=?, rev=rev+1, updated_at=? WHERE id=?",
        (spans["left_start"], spans["left_end"], spans["right_start"], spans["right_end"], now, group["id"]),
    )
    db.execute("DELETE FROM groups WHERE id=?", (neighbor["id"],))
    renumber(db)
    return {"group_id": group["id"], "merged_id": neighbor["id"], "spans": spans}


# --------------------------------------------------------------------------- 输入/输出辅助
def input_data() -> dict:
    if request.is_json:
        return request.get_json(silent=True) or {}
    return {k: v for k, v in request.form.items()}


def wants_json() -> bool:
    return request.is_json or request.path.startswith("/api/")


def clean_user(data: dict) -> str:
    value = str(data.get("user") or "").strip()
    return value[:60] or "匿名"


def int_field(data: dict, name: str, required: bool = True):
    raw = data.get(name)
    if raw is None or str(raw).strip() == "":
        if required:
            raise ValueError(f"缺少 {name}")
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是整数")


def reply(ok: bool, message: str, status: int = 200, **extra):
    payload = {"ok": ok, "message": message, **extra}
    if wants_json():
        return jsonify(payload), status
    flash(message, "success" if ok else "error")
    return redirect(url_for("proof.index"), code=303)


def conflict_reply(
    draft_id: int,
    message: str,
    current_rev: int | None,
    group_id: int | None,
    **extra,
):
    return reply(
        False,
        message,
        status=409,
        conflict=True,
        draft_id=draft_id,
        current_rev=current_rev,
        group_id=group_id,
        **extra,
    )


# --------------------------------------------------------------------------- 页面
bp = Blueprint("proof", __name__)


@bp.get("/")
def index():
    db = get_db()
    state = build_state(db)
    return render_template("index.html", state=state, action_labels=ACTION_LABELS)


@bp.get("/print")
def print_view():
    db = get_db()
    state = build_state(db)
    status = 200 if state["ready"] else 409
    return render_template(
        "print.html", state=state, blocked=not state["ready"], generated=utc_now()
    ), status


@bp.get("/api/state")
def api_state():
    return jsonify(build_state(get_db()))


@bp.get("/healthz")
def healthz():
    db = get_db()
    db.execute("SELECT 1")
    return jsonify({"ok": True, "db": current_app.config["DB_PATH"]})


# --------------------------------------------------------------------------- 稿件载入
@bp.post("/groups/load")
def groups_load():
    data = input_data()
    left_raw = str(data.get("left_raw") or "")
    right_raw = str(data.get("right_raw") or "")
    left = parse_paragraphs(left_raw)
    right = parse_paragraphs(right_raw)
    if not left and not right:
        return reply(False, "两栏都是空的，没有可载入的段落", 400)
    reset = str(data.get("reset") or "").lower() in ("1", "true", "yes", "on")
    user = clean_user(data)
    db = get_db()
    existing = db.execute("SELECT COUNT(*) AS n FROM groups").fetchone()["n"]
    if existing and not reset:
        return reply(False, "已有分组。换稿会清空分组与确认，请勾选“清空并重新配对”后再载入", 400)
    with write_tx(db):
        meta_set(db, "left_raw", left_raw)
        meta_set(db, "right_raw", right_raw)
        meta_set(db, "loaded_by", user)
        meta_set(db, "loaded_at", utc_now())
        count = auto_pair(db, left, right)
    return reply(
        True,
        f"已载入并配对：左栏 {len(left)} 段、右栏 {len(right)} 段，共 {count} 组。旧分组、确认与草稿已清空。",
        groups=count,
        left_total=len(left),
        right_total=len(right),
    )


@bp.post("/groups/autopair")
def groups_autopair():
    data = input_data()
    user = clean_user(data)
    db = get_db()
    left, right = get_texts(db)
    if not left and not right:
        return reply(False, "还没有稿件，请先粘贴并载入", 400)
    with write_tx(db):
        count = auto_pair(db, left, right)
        meta_set(db, "autopaired_by", user)
        meta_set(db, "autopaired_at", utc_now())
    return reply(
        True,
        f"已清空旧分组并按原序重新配对，共 {count} 组；确认与草稿已一并清空。",
        groups=count,
    )


# --------------------------------------------------------------------------- 确认
@bp.post("/groups/<int:group_id>/confirm")
def group_confirm(group_id: int):
    data = input_data()
    user = clean_user(data)
    try:
        base_rev = int_field(data, "base_rev")
    except ValueError as exc:
        return reply(False, str(exc), 400)
    db = get_db()
    with write_tx(db):
        group = fetch_group(db, group_id)
        if group is None:
            draft_id = record_conflict(
                db,
                group_id=group_id,
                user=user,
                action="confirm",
                base_rev=base_rev,
                current_rev=None,
                reason="该组已不存在（可能已被并入其他组）；旧页面的确认不能落版",
                payload={"snapshot": None},
            )
            return conflict_reply(
                draft_id,
                f"确认被挡下：组 #{group_id} 已不存在（可能已被并组）。草稿已保留，旧页面不能替新组确认。",
                None,
                group_id,
            )
        if base_rev != group["rev"]:
            draft_id = record_conflict(
                db,
                group_id=group_id,
                user=user,
                action="confirm",
                base_rev=base_rev,
                current_rev=group["rev"],
                reason="页面基于旧版本；改组后的组必须重新核对，旧页面的确认不能落版",
                payload={"snapshot": group_snapshot(group)},
            )
            return conflict_reply(
                draft_id,
                f"确认被挡下：组 #{group_id} 已改版（你看到 r{base_rev}，当前 r{group['rev']}）。草稿已保留，请重新核对后再确认。",
                group["rev"],
                group_id,
            )
        existing = current_confirmation(db, group_id, group["rev"])
        if existing is not None:
            return reply(True, f"组 #{group_id} 已由 {existing['user']} 于 {existing['created_at']} 确认，无需重复。",
                         already=True, user=existing["user"])
        db.execute(
            "INSERT INTO confirmations(group_id, rev, user, created_at) VALUES (?, ?, ?, ?)",
            (group_id, group["rev"], user, utc_now()),
        )
    return reply(True, f"组 #{group_id}（r{group['rev']}）已由 {user} 确认。", rev=group["rev"], user=user)


@bp.post("/groups/<int:group_id>/unconfirm")
def group_unconfirm(group_id: int):
    data = input_data()
    user = clean_user(data)
    try:
        base_rev = int_field(data, "base_rev")
    except ValueError as exc:
        return reply(False, str(exc), 400)
    db = get_db()
    with write_tx(db):
        group = fetch_group(db, group_id)
        if group is None:
            draft_id = record_conflict(
                db,
                group_id=group_id,
                user=user,
                action="unconfirm",
                base_rev=base_rev,
                current_rev=None,
                reason="该组已不存在；撤销请求被挡下",
                payload={"snapshot": None},
            )
            return conflict_reply(draft_id, f"撤销被挡下：组 #{group_id} 已不存在。", None, group_id)
        if base_rev != group["rev"]:
            draft_id = record_conflict(
                db,
                group_id=group_id,
                user=user,
                action="unconfirm",
                base_rev=base_rev,
                current_rev=group["rev"],
                reason="页面基于旧版本；撤销请求被挡下",
                payload={"snapshot": group_snapshot(group)},
            )
            return conflict_reply(
                draft_id,
                f"撤销被挡下：组 #{group_id} 已改版（你看到 r{base_rev}，当前 r{group['rev']}）。",
                group["rev"],
                group_id,
            )
        conf = current_confirmation(db, group_id, group["rev"])
        if conf is None:
            return reply(True, f"组 #{group_id} 在 r{group['rev']} 没有确认，无需撤销。", already=True)
        db.execute(
            "UPDATE confirmations SET revoked=1, revoked_at=? WHERE id=?",
            (utc_now(), conf["id"]),
        )
    return reply(True, f"组 #{group_id} 的确认已撤销，需要重新核对。")


# --------------------------------------------------------------------------- 拆组
@bp.post("/groups/<int:group_id>/split")
def group_split(group_id: int):
    data = input_data()
    user = clean_user(data)
    try:
        base_rev = int_field(data, "base_rev")
        cut_left = int_field(data, "cut_left", required=False)
        cut_right = int_field(data, "cut_right", required=False)
    except ValueError as exc:
        return reply(False, str(exc), 400)
    db = get_db()
    with write_tx(db):
        group = fetch_group(db, group_id)
        if group is None:
            draft_id = record_conflict(
                db,
                group_id=group_id,
                user=user,
                action="split",
                base_rev=base_rev,
                current_rev=None,
                reason="该组已不存在（可能已被并入其他组）；拆组未执行",
                payload={"cuts": {"left": cut_left, "right": cut_right}, "snapshot": None},
            )
            return conflict_reply(
                draft_id,
                f"拆组被挡下：组 #{group_id} 已不存在（可能已被并组）。草稿已保留。",
                None,
                group_id,
            )
        if base_rev != group["rev"]:
            draft_id = record_conflict(
                db,
                group_id=group_id,
                user=user,
                action="split",
                base_rev=base_rev,
                current_rev=group["rev"],
                reason="页面基于旧版本；拆组未执行，草稿保留",
                payload={"cuts": {"left": cut_left, "right": cut_right},
                         "snapshot": group_snapshot(group)},
            )
            return conflict_reply(
                draft_id,
                f"拆组被挡下：组 #{group_id} 已被改动（你看到 r{base_rev}，当前 r{group['rev']}）。草稿已保留。",
                group["rev"],
                group_id,
            )
        try:
            result = apply_split(db, group, cut_left, cut_right)
        except ValueError as exc:
            return reply(False, f"拆组未执行：{exc}", 400)
    return reply(
        True,
        f"已拆组：组 #{group_id} 保留前段（r{group['rev'] + 1}），新组 #{result['new_group_id']}（r1）；两栏对应关系已变，需重新核对。",
        **result,
    )


# --------------------------------------------------------------------------- 并组
@bp.post("/groups/<int:group_id>/merge")
def group_merge(group_id: int):
    data = input_data()
    user = clean_user(data)
    try:
        base_rev = int_field(data, "base_rev")
        neighbor_id = int_field(data, "neighbor_id")
        neighbor_rev = int_field(data, "neighbor_rev")
    except ValueError as exc:
        return reply(False, str(exc), 400)
    db = get_db()
    with write_tx(db):
        group = fetch_group(db, group_id)
        neighbor = fetch_group(db, neighbor_id)
        if group is None or neighbor is None:
            missing = group_id if group is None else neighbor_id
            draft_id = record_conflict(
                db,
                group_id=missing,
                user=user,
                action="merge",
                base_rev=base_rev,
                current_rev=None,
                reason="待并的相邻组已不存在（可能已被并入）；并组未执行",
                payload={"neighbor_id": neighbor_id, "neighbor_rev": neighbor_rev,
                         "snapshot": {"group": group_snapshot(group), "neighbor": group_snapshot(neighbor)}},
            )
            return conflict_reply(
                draft_id,
                f"并组被挡下：组 #{missing} 已不存在（可能已被并组）。草稿已保留。",
                None,
                missing,
            )
        if group["rev"] != base_rev or neighbor["rev"] != neighbor_rev:
            draft_id = record_conflict(
                db,
                group_id=group_id,
                user=user,
                action="merge",
                base_rev=base_rev,
                current_rev=group["rev"],
                reason="页面基于旧版本；并组未执行，草稿保留",
                payload={"neighbor_id": neighbor_id, "neighbor_rev": neighbor_rev,
                         "snapshot": {"group": group_snapshot(group), "neighbor": group_snapshot(neighbor)}},
            )
            return conflict_reply(
                draft_id,
                f"并组被挡下：组 #{group_id} 或邻组已被改动。草稿已保留。",
                group["rev"],
                group_id,
            )
        if neighbor["ordinal"] != group["ordinal"] + 1:
            return reply(False, "只能与紧邻的下一组合并", 400)
        try:
            result = apply_merge(db, group, neighbor)
        except ValueError as exc:
            return reply(False, f"并组未执行：{exc}", 400)
    return reply(
        True,
        f"已并组：组 #{group_id} 吸收组 #{neighbor_id}，现为 r{group['rev'] + 1}；对应关系已变，需重新核对。",
        **result,
    )


# --------------------------------------------------------------------------- 草稿
@bp.post("/drafts/<int:draft_id>/apply")
def draft_apply(draft_id: int):
    data = input_data()
    user = clean_user(data)
    db = get_db()
    with write_tx(db):
        draft = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if draft is None:
            return reply(False, "草稿不存在", 404)
        if draft["status"] != "pending":
            return reply(False, f"草稿已处理（{draft['status']}），不能再落版", 409)
        try:
            payload = json.loads(draft["payload"])
        except Exception:
            return reply(False, "草稿内容无法解析", 400)
        action = payload.get("action") or draft["action"]
        gid = payload.get("group_id") or draft["group_id"]
        if action == "confirm":
            return reply(
                False,
                "确认草稿不能自动落版：旧页面不能替改组后的新组确认。请重新核对当前版本并手动确认。",
                409,
                recheck_required=True,
            )
        if action not in ("split", "merge"):
            return reply(False, "该草稿不支持自动落版", 409)
        group = fetch_group(db, gid) if gid else None
        if group is None:
            return reply(False, "原组已不存在，草稿无法自动落版；请核对当前分组后重做。", 409)
        try:
            if action == "split":
                cuts = payload.get("cuts", {})
                result = apply_split(db, group, cuts.get("left"), cuts.get("right"))
            else:
                neighbor = fetch_group(db, payload.get("neighbor_id"))
                if neighbor is None:
                    return reply(False, "邻组已不存在，草稿无法自动落版。", 409)
                result = apply_merge(db, group, neighbor)
        except ValueError as exc:
            return reply(False, f"草稿在当前版本上无法落版：{exc}；请手动重做。", 409)
        now = utc_now()
        db.execute("UPDATE drafts SET status='applied', updated_at=? WHERE id=?", (now, draft_id))
        db.execute("UPDATE conflicts SET resolved=1 WHERE draft_id=?", (draft_id,))
    return reply(True, f"草稿 #{draft_id} 已按当前版本落版；相关组进入需重审状态。", **result)


@bp.post("/drafts/<int:draft_id>/discard")
def draft_discard(draft_id: int):
    db = get_db()
    with write_tx(db):
        draft = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if draft is None:
            return reply(False, "草稿不存在", 404)
        if draft["status"] != "pending":
            return reply(False, f"草稿已处理（{draft['status']}），不能重复丢弃", 409)
        now = utc_now()
        db.execute("UPDATE drafts SET status='discarded', updated_at=? WHERE id=?", (now, draft_id))
        db.execute("UPDATE conflicts SET resolved=1 WHERE draft_id=?", (draft_id,))
    return reply(True, f"草稿 #{draft_id} 已丢弃，冲突记录已关闭。")


# --------------------------------------------------------------------------- 应用
def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        DB_PATH=db_path or os.environ.get("DB_PATH", DEFAULT_DB),
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-proofread-secret"),
        JSON_AS_ASCII=False,
    )
    init_db(app.config["DB_PATH"])
    app.teardown_appcontext(close_db)
    app.register_blueprint(bp)
    return app


if __name__ == "__main__":
    application = create_app()
    application.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        debug=os.environ.get("FLASK_DEBUG") == "1",
        threaded=True,
    )
