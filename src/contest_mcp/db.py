"""SQLite 저장소: 공고 upsert, 그룹 중복 제거 조회, 내 제출 상태."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

from . import util

SCHEMA = """
CREATE TABLE IF NOT EXISTS contest (
    id              TEXT PRIMARY KEY,   -- source:key
    source          TEXT NOT NULL,
    key             TEXT NOT NULL,
    group_id        TEXT NOT NULL,      -- 이름 정규화 해시 (소스 간 중복 묶기)
    name            TEXT NOT NULL,
    host            TEXT,
    url             TEXT,
    field           TEXT,
    apply_start     TEXT,
    apply_end       TEXT,
    apply_end_basis TEXT,               -- badge | list | detail
    apply_end_list  TEXT,               -- 목록이 마지막으로 말한 마감일 (연장 감지용)
    status_raw      TEXT,
    views           INTEGER,
    eligibility     TEXT,
    region          TEXT,
    prize           TEXT,
    detail_json     TEXT,
    detail_at       TEXT,
    first_seen      TEXT,
    last_seen       TEXT
);
CREATE INDEX IF NOT EXISTS idx_contest_group ON contest(group_id);
CREATE INDEX IF NOT EXISTS idx_contest_end ON contest(apply_end);
CREATE TABLE IF NOT EXISTS my_list (
    contest_id TEXT PRIMARY KEY,
    state      TEXT NOT NULL,           -- submitted | dropped | skip
    note       TEXT,
    updated_at TEXT NOT NULL,
    submitted_at TEXT,                  -- 제출일 (YYYY-MM-DD)
    channel    TEXT,                    -- email | form | site | other
    proof      TEXT,                    -- 상장/증빙 발급: yes | no | unknown
    proof_path TEXT,                    -- 증빙 파일 경로
    result     TEXT,                    -- pending | announced | won | lost
    result_note TEXT
);
CREATE TABLE IF NOT EXISTS idea (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    label      TEXT NOT NULL,
    tokens     TEXT NOT NULL,           -- 병합·유사도용 토큰(공백 구분)
    contest_ids TEXT,                   -- 이 아이디어를 낸 공고 id 목록(JSON)
    note       TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_run (
    source    TEXT PRIMARY KEY,
    last_run  TEXT,
    fetched   INTEGER,
    kept      INTEGER,
    error     TEXT
);
CREATE TABLE IF NOT EXISTS change_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    contest_id TEXT NOT NULL,
    seen_at    TEXT NOT NULL,
    field      TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT,
    basis      TEXT,
    UNIQUE(contest_id, field, old_value, new_value)
);
CREATE INDEX IF NOT EXISTS idx_change_seen ON change_log(seen_at);
"""

# 변경 감지 대상. 조회수(views)·현황 문구(status_raw)는 매번 흔들려서 제외한다.
TRACKED_FIELDS = ("name", "apply_start", "apply_end", "prize")

BASIS_RANK = {"badge": 0, "list": 1, "detail": 2}
MIN_MERGE_TOKENS = 3
STALE_UNDATED_DAYS = 14


def _mergeable(left: set[str], right: set[str]) -> bool:
    """한쪽 이름의 의미 토큰이 다른 쪽에 통째로 들어 있으면 같은 공고로 본다.

    토큰이 3개 미만인 짧은 이름은 오병합 위험이 커서 묶지 않는다.
    """
    if not left or not right:
        return False
    small, big = (left, right) if len(left) <= len(right) else (right, left)
    return len(small) >= MIN_MERGE_TOKENS and small <= big


MY_LIST_COLUMNS = {
    "submitted_at": "TEXT",
    "channel": "TEXT",
    "proof": "TEXT",
    "proof_path": "TEXT",
    "result": "TEXT",
    "result_note": "TEXT",
}

# 값 검증: 오타가 DB에 들어가면 '증빙 미확인' 필터가 조용히 틀린다.
ALLOWED_CHANNELS = frozenset({"email", "form", "site", "other"})
ALLOWED_PROOF = frozenset({"yes", "no", "unknown"})
ALLOWED_RESULTS = frozenset({"pending", "announced", "won", "lost"})


CONTEST_COLUMNS = {"apply_end_list": "TEXT"}


def _migrate(conn: sqlite3.Connection) -> None:
    """이전 버전 DB에 없는 컬럼을 붙인다(파괴적 변경 없음)."""
    for table, columns in (("my_list", MY_LIST_COLUMNS), ("contest", CONTEST_COLUMNS)):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column, ddl in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def connect(path: str | Path) -> sqlite3.Connection:
    """DB 연결 (없으면 스키마 생성, 구버전이면 컬럼 추가)."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


def _row(record: dict, base: dt.date) -> dict:
    name = record["name"]
    basis = record.get("apply_end_basis") or "list"
    # 목록이 말한 날짜만 '목록 값'으로 기억한다. 상세에서 온 날짜를 섞으면 다음 목록 값이 '이동'으로 보인다.
    listed = record.get("apply_end") if basis != "detail" else None
    return {
        "id": f"{record['source']}:{record['key']}",
        "source": record["source"],
        "key": str(record["key"]),
        "group_id": util.group_id(name),
        "name": name,
        "host": record.get("host") or "",
        "url": record.get("url") or "",
        "field": record.get("field"),
        "apply_start": record.get("apply_start"),
        "apply_end": record.get("apply_end"),
        "apply_end_basis": basis,
        "apply_end_list": listed,
        "status_raw": record.get("status_raw"),
        "views": record.get("views"),
        "eligibility": record.get("eligibility"),
        "region": record.get("region"),
        "prize": record.get("prize"),
        "first_seen": base.isoformat(),
        "last_seen": base.isoformat(),
    }


def upsert_many(conn: sqlite3.Connection, records: list[dict], base: dt.date | None = None) -> dict:
    """레코드를 저장. 상세에서 얻은 마감일(basis=detail)은 목록 날짜로 덮어쓰지 않는다.

    단, **소스가 스스로 날짜를 옮긴 경우**(직전 목록 값과 이번 목록 값이 다름)는 예외다.
    그건 상세 캐시가 낡았다는 뜻이므로 새 값을 받아들여 변경으로 기록하고, 상세를 다시 받게 한다.
    """
    ref = base or util.today()
    stats = {"new": 0, "updated": 0}
    for record in records:
        if not record.get("name"):
            continue
        fresh = _row(record, ref)
        existing = conn.execute(
            "SELECT name, apply_start, apply_end, apply_end_basis, apply_end_list, prize "
            "FROM contest WHERE id = ?",
            (fresh["id"],),
        ).fetchone()
        if existing is None:
            columns = ", ".join(fresh)
            placeholders = ", ".join("?" * len(fresh))
            conn.execute(f"INSERT INTO contest ({columns}) VALUES ({placeholders})", tuple(fresh.values()))
            stats["new"] += 1
            continue

        old_rank = BASIS_RANK.get(existing["apply_end_basis"] or "list", 0)
        new_rank = BASIS_RANK.get(fresh["apply_end_basis"], 0)
        listed = fresh["apply_end_list"]
        previous_listed = existing["apply_end_list"]
        if not listed:
            fresh["apply_end_list"] = previous_listed  # 이번에 날짜가 안 왔으면 직전 목록 값을 유지
        if existing["apply_end"] and old_rank > new_rank:
            moved = bool(listed and previous_listed and listed != previous_listed)
            if moved and listed != existing["apply_end"]:
                # 새 값을 그대로 두면 아래 변경 감지가 '기존 → 새 값'으로 기록한다.
                fresh["detail_at"] = None  # 상세 캐시 만료 → 다음 조회 때 원문을 다시 받는다
            else:
                fresh["apply_end"] = existing["apply_end"]
                fresh["apply_end_basis"] = existing["apply_end_basis"]
        # 이번 목록에 날짜가 빠져서 왔다고 알던 날짜를 지우지 않는다(지워지면 '날짜 없는 공고'가 된다).
        if not fresh["apply_end"] and existing["apply_end"]:
            fresh["apply_end"] = existing["apply_end"]
            fresh["apply_end_basis"] = existing["apply_end_basis"]
        if not fresh["apply_start"] and existing["apply_start"]:
            fresh["apply_start"] = existing["apply_start"]

        for field in TRACKED_FIELDS:
            old_value = existing[field]
            new_value = fresh.get(field)
            if not old_value or not new_value or old_value == new_value:
                continue
            _log_change(conn, fresh["id"], field, old_value, new_value, fresh["apply_end_basis"], ref)

        assignments = ", ".join(f"{column} = ?" for column in fresh if column not in {"id", "first_seen"})
        values = [value for column, value in fresh.items() if column not in {"id", "first_seen"}]
        conn.execute(
            f"UPDATE contest SET {assignments} WHERE id = ?",
            (*values, fresh["id"]),
        )
        stats["updated"] += 1
    conn.commit()
    return stats


def _log_change(
    conn: sqlite3.Connection,
    contest_id: str,
    field: str,
    old_value: str,
    new_value: str,
    basis: str | None,
    seen_at: dt.date,
) -> None:
    """필드가 실제로 바뀌었을 때만 기록(같은 전이 재기록은 UNIQUE가 막는다)."""
    conn.execute(
        "INSERT OR IGNORE INTO change_log (contest_id, seen_at, field, old_value, new_value, basis) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (contest_id, seen_at.isoformat(), field, old_value, new_value, basis),
    )


def changes(conn: sqlite3.Connection, *, days: int = 7, base: dt.date | None = None) -> list[dict]:
    """최근 ``days`` 일 안에 감지된 공고 변경(마감 연장·시상 변경·제목 변경 등)."""
    ref = base or util.today()
    since = (ref - dt.timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT g.contest_id, g.seen_at, g.field, g.old_value, g.new_value, g.basis, "
        "       c.name, c.url, c.source "
        "FROM change_log g LEFT JOIN contest c ON c.id = g.contest_id "
        "WHERE g.seen_at >= ? ORDER BY g.seen_at DESC, g.id DESC",
        (since,),
    ).fetchall()
    return [dict(row) for row in rows]


def _group(rows: list[sqlite3.Row], base: dt.date) -> list[dict]:
    """같은 공고를 하나로 묶는다: (1) 이름 정규화 해시 동일, (2) 토큰 포함관계.

    (2)는 주최명이 제목 앞에 붙어 이름이 달라진 경우를 잡는다
    (예: ``한국보건의료정보원 2026년 제6회 진료정보교류 …`` ⊃ ``제6회 진료정보교류 …``).
    짧은 이름이 우연히 포함되는 오병합을 막으려고 토큰 3개 이상일 때만 인정한다.
    """
    parent = {row["id"]: row["id"] for row in rows}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    by_group: dict[str, list[str]] = {}
    for row in rows:
        if row["group_id"]:
            by_group.setdefault(row["group_id"], []).append(row["id"])
    for ids in by_group.values():
        for other in ids[1:]:
            union(ids[0], other)

    tokens = {row["id"]: util.name_tokens(row["name"]) for row in rows}
    index: dict[str, list[str]] = {}
    for rid, token_set in tokens.items():
        for token in token_set:
            index.setdefault(token, []).append(rid)
    for rid, token_set in tokens.items():
        candidates: set[str] = set()
        for token in token_set:
            candidates.update(index.get(token, ()))
        candidates.discard(rid)
        for other in candidates:
            if _mergeable(token_set, tokens[other]):
                union(rid, other)

    buckets: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        buckets.setdefault(find(row["id"]), []).append(row)

    grouped: list[dict] = []
    for group_rows in buckets.values():
        best = sorted(
            group_rows,
            key=lambda r: (
                -BASIS_RANK.get(r["apply_end_basis"] or "list", 0),
                r["apply_end"] or "9999-12-31",
            ),
        )[0]
        sources = sorted({r["source"] for r in group_rows})
        ends = sorted({r["apply_end"] for r in group_rows if r["apply_end"]})
        # 상세 원문에서 확인한 날짜가 있으면 그 값이 우선한다. 없으면 소스들 중 가장 이른 날짜(보수적).
        detail_end = best["apply_end"] if best["apply_end_basis"] == "detail" else None
        end = detail_end or (ends[0] if ends else best["apply_end"])
        detail = json.loads(best["detail_json"]) if best["detail_json"] else None
        grouped.append(
            {
                "id": best["id"],
                "ids": [r["id"] for r in group_rows],
                "name": best["name"],
                "host": best["host"],
                "url": best["url"],
                "field": best["field"],
                "region": best["region"],
                "apply_start": best["apply_start"],
                "apply_end": end,
                "apply_end_by_source": {
                    r["source"]: r["apply_end"] for r in group_rows if r["apply_end"]
                },
                "dday": util.dday_of(end, base),
                "status": util.status_of(best["apply_start"], end, base),
                "sources": sources,
                "views": max((r["views"] or 0) for r in group_rows) or None,
                "eligibility": best["eligibility"],
                "prize": best["prize"],
                "detail_cached": detail is not None,
                "detail_checked_at": best["detail_at"],
            }
        )
    return grouped


def _open_clause(ref: dt.date) -> tuple[str, list[object]]:
    """'진행 중' 조건. 마감일이 없는 공고는 목록에서 최근에 보인 것만 진행 중으로 친다."""
    stale = (ref - dt.timedelta(days=STALE_UNDATED_DAYS)).isoformat()
    return ("(apply_end >= ? OR (apply_end IS NULL AND last_seen >= ?))", [ref.isoformat(), stale])


def search(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    field: str | None = None,
    region: str | None = None,
    dday_max: int | None = 45,
    status: str = "open",
    limit: int = 20,
    sort: str = "dday",
    base: dt.date | None = None,
    include_undated: bool = True,
) -> list[dict]:
    """그룹 중복을 제거한 검색. ``status='all'`` 이면 마감 포함.

    ``sort``: ``dday``(마감 임박) · ``views_low``(조회 적은 순 = 경쟁 약함) · ``views_high`` · ``name``.

    마감일이 없는 공고는 날짜로 닫을 수 없으므로, 목록에서 ``STALE_UNDATED_DAYS`` 일 넘게 안 보이면
    진행 중으로 치지 않는다. ``include_undated=False`` 면 마감일 없는 공고를 아예 뺀다("D-N 이내" 용).
    """
    ref = base or util.today()
    clauses: list[str] = []
    params: list[object] = []
    if query:
        clauses.append("(name LIKE ? OR host LIKE ?)")
        params.extend([f"%{query}%", f"%{query}%"])
    if field:
        clauses.append("field LIKE ?")
        params.append(f"%{field}%")
    if region:
        clauses.append("region LIKE ?")
        params.append(f"%{region}%")
    if status == "open":
        clause, clause_params = _open_clause(ref)
        clauses.append(clause)
        params.extend(clause_params)
    elif status == "upcoming":
        clauses.append("apply_start > ?")
        params.append(ref.isoformat())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM contest {where}", params).fetchall()
    grouped = _group(rows, ref)
    for item in grouped:
        if item["status"] == "closed":
            item["status"] = util.status_of(item["apply_start"], item["apply_end"], ref)
    if status == "open":
        grouped = [item for item in grouped if item["status"] in {"open", "unknown"}]
    elif status == "upcoming":
        grouped = [item for item in grouped if item["status"] == "upcoming"]
    if not include_undated:
        grouped = [item for item in grouped if item["dday"] is not None]
    if dday_max is not None:
        grouped = [item for item in grouped if item["dday"] is None or item["dday"] <= dday_max]
    if sort == "views_low":
        grouped.sort(
            key=lambda item: (item["views"] is None, item["views"] or 0, item["dday"] is None, item["dday"] or 0)
        )
    elif sort == "views_high":
        grouped.sort(key=lambda item: (item["views"] is None, -(item["views"] or 0)))
    elif sort == "name":
        grouped.sort(key=lambda item: item["name"])
    else:
        grouped.sort(key=lambda item: (item["dday"] is None, item["dday"] or 0))
    return grouped[:limit]


class AmbiguousIdent(ValueError):
    """ident가 둘 이상의 공고에 걸린다 — 아무거나 고르면 엉뚱한 공고에 기록이 남는다."""

    def __init__(self, ident: str, ids: list[str]) -> None:
        self.ident = ident
        self.ids = ids
        shown = ", ".join(ids[:5])
        super().__init__(f"'{ident}'에 해당하는 공고가 여러 개입니다({shown}). source:key 형태의 id로 지정하세요.")


MIN_URL_FRAGMENT = 6  # 이보다 짧은 조각으로 URL 부분 일치를 하면 아무 공고나 걸린다


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _resolve(conn: sqlite3.Connection, ident: str) -> sqlite3.Row | None:
    """ident → contest 행 1개. 정확 일치(id·url) → key 일치 → URL 부분 일치 순이며, 여러 개면 고르지 않는다."""
    if not ident:
        return None
    for column in ("id", "url"):
        row = conn.execute(f"SELECT * FROM contest WHERE {column} = ?", (ident,)).fetchone()
        if row is not None:
            return row
    tail = ident.rstrip("/").rsplit("=", 1)[-1].strip()
    if not tail:
        return None
    rows = conn.execute("SELECT * FROM contest WHERE key = ? LIMIT 6", (tail,)).fetchall()
    if not rows and len(tail) >= MIN_URL_FRAGMENT:
        rows = conn.execute(
            "SELECT * FROM contest WHERE url LIKE ? ESCAPE '\\' LIMIT 6",
            (f"%{_like_escape(tail)}%",),
        ).fetchall()
    if len(rows) > 1:
        raise AmbiguousIdent(ident, [row["id"] for row in rows])
    return rows[0] if rows else None


def get(conn: sqlite3.Connection, ident: str, base: dt.date | None = None) -> dict | None:
    """id·url·ix·contest_pk 어느 형태로도 조회. 여러 공고에 걸리면 ``AmbiguousIdent`` 를 올린다."""
    row = _resolve(conn, (ident or "").strip())
    if row is None:
        return None
    ref = base or util.today()
    pool: dict[str, sqlite3.Row] = {row["id"]: row}
    if row["group_id"]:  # 정규화한 이름이 빈 문자열인 행끼리는 같은 공고가 아니다
        for sibling in conn.execute("SELECT * FROM contest WHERE group_id = ?", (row["group_id"],)):
            pool.setdefault(sibling["id"], sibling)
    # 진행 중인 공고는 search와 같은 기준(이름 토큰 포함관계)으로 묶어, 검색에서 본 묶음과 같게 한다.
    # 마감된 공고까지 넣으면 회차만 다른 지난 공고와 합쳐질 수 있어, 그때는 이름이 같은 행만 본다.
    if util.status_of(row["apply_start"], row["apply_end"], ref) != "closed":
        clause, clause_params = _open_clause(ref)
        for other in conn.execute(f"SELECT * FROM contest WHERE {clause}", clause_params):
            pool.setdefault(other["id"], other)
    item = next(group for group in _group(list(pool.values()), ref) if row["id"] in group["ids"])
    siblings = [pool[contest_id] for contest_id in item["ids"]]
    # 상세는 대표 id에 저장된다(save_detail). 요청한 행이 대표가 아니어도 그 캐시를 읽어야 한다.
    by_id = {sibling["id"]: sibling for sibling in siblings}
    cached = [by_id[item["id"]], row, *siblings]
    holder = next((candidate for candidate in cached if candidate["detail_json"]), None)
    item["detail"] = json.loads(holder["detail_json"]) if holder is not None else None
    if holder is not None:
        item["detail_checked_at"] = holder["detail_at"]
    return item


def save_detail(
    conn: sqlite3.Connection,
    contest_id: str,
    detail: dict,
    *,
    apply_end: str | None = None,
    base: dt.date | None = None,
) -> None:
    """상세 파싱 결과를 저장. 원문에서 얻은 마감일은 basis=detail로 승격한다."""
    ref = (base or util.today()).isoformat()
    conn.execute(
        "UPDATE contest SET detail_json = ?, detail_at = ? WHERE id = ?",
        (json.dumps(detail, ensure_ascii=False), ref, contest_id),
    )
    if apply_end:
        conn.execute(
            "UPDATE contest SET apply_end = ?, apply_end_basis = 'detail' WHERE id = ?",
            (apply_end, contest_id),
        )
    # 지역은 상세 표(대회지역)에서만 얻는다. 이미 값이 있으면 덮지 않는다.
    region = util.norm_region(detail.get("region")) if isinstance(detail, dict) else None
    if region:
        conn.execute(
            "UPDATE contest SET region = ? WHERE id = ? AND (region IS NULL OR region = '')",
            (region, contest_id),
        )
    conn.commit()


def set_state(
    conn: sqlite3.Connection,
    contest_id: str,
    state: str,
    note: str = "",
    base: dt.date | None = None,
    *,
    submitted_at: str | None = None,
    channel: str | None = None,
    proof: str | None = None,
    proof_path: str | None = None,
    result: str | None = None,
    result_note: str | None = None,
) -> None:
    """내 상태 기록. 넘기지 않은 필드는 기존 값을 유지한다."""
    for value, allowed, label in (
        (channel, ALLOWED_CHANNELS, "channel"),
        (proof, ALLOWED_PROOF, "proof"),
        (result, ALLOWED_RESULTS, "result"),
    ):
        if value is not None and value not in allowed:
            raise ValueError(f"{label} 값이 올바르지 않습니다: {value} (허용: {', '.join(sorted(allowed))})")
    ref = (base or util.today()).isoformat()
    conn.execute(
        "INSERT INTO my_list (contest_id, state, note, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(contest_id) DO NOTHING",
        (contest_id, state, note, ref),
    )
    updates: dict[str, object] = {"state": state, "note": note, "updated_at": ref}
    for column, value in (
        ("submitted_at", submitted_at),
        ("channel", channel),
        ("proof", proof),
        ("proof_path", proof_path),
        ("result", result),
        ("result_note", result_note),
    ):
        if value is not None:
            updates[column] = value
    assignments = ", ".join(f"{column} = ?" for column in updates)
    conn.execute(
        f"UPDATE my_list SET {assignments} WHERE contest_id = ?",
        (*updates.values(), contest_id),
    )
    conn.commit()


def add_manual_contest(
    conn: sqlite3.Connection,
    name: str,
    *,
    host: str | None = None,
    url: str | None = None,
    apply_end: str | None = None,
    field: str | None = None,
    base: dt.date | None = None,
) -> str:
    """소스에 없는 공고를 직접 등록한다(`manual:` 네임스페이스).

    공기업·지자체가 자체 접수하는 공모전은 수집 소스에 없으므로, 사용자가 이름만 주고
    등록할 수 있어야 ``mark`` 로 제출 이력을 남길 수 있다. 같은 이름이면 같은 id 가 나온다.
    """
    clean = (name or "").strip()
    if not clean:
        raise ValueError("공고 이름이 비어 있습니다")
    if apply_end is not None:
        if not apply_end:
            apply_end = None
        else:
            try:
                dt.date.fromisoformat(apply_end)
            except ValueError as exc:
                raise ValueError(f"마감일은 YYYY-MM-DD 형식이어야 합니다: {apply_end}") from exc
    key = util.group_id(clean)
    cid = f"manual:{key}"
    ref = (base or util.today()).isoformat()
    conn.execute(
        "INSERT INTO contest (id, source, key, group_id, name, host, url, field, apply_end, "
        "apply_end_basis, first_seen, last_seen) VALUES (?, 'manual', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, host=excluded.host, url=excluded.url, "
        "apply_end=COALESCE(excluded.apply_end, contest.apply_end), last_seen=excluded.last_seen",
        (cid, key, key, clean, host or "", url or "", field, apply_end, "detail" if apply_end else None, ref, ref),
    )
    conn.commit()
    return cid


def my_list(
    conn: sqlite3.Connection,
    state: str | None = None,
    *,
    missing_proof: bool = False,
) -> list[dict]:
    """내가 표시한 공고. ``missing_proof`` 면 제출했는데 증빙(상장 등)이 확인되지 않은 건만."""
    sql = (
        "SELECT m.contest_id, m.state, m.note, m.updated_at, m.submitted_at, m.channel, m.proof, "
        "       m.proof_path, m.result, m.result_note, "
        "       c.name, c.host, c.url, c.apply_end "
        "FROM my_list m LEFT JOIN contest c ON c.id = m.contest_id"
    )
    clauses: list[str] = []
    params: list[object] = []
    if state:
        clauses.append("m.state = ?")
        params.append(state)
    if missing_proof:
        clauses.append("m.state = 'submitted' AND (m.proof IS NULL OR m.proof != 'yes')")
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY COALESCE(m.submitted_at, m.updated_at) DESC"
    return [dict(row) for row in conn.execute(sql, params)]


def submitted_ids(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT contest_id FROM my_list WHERE state = 'submitted'")}


def flag_submitted(conn: sqlite3.Connection, items: list[dict]) -> list[dict]:
    """검색 결과에 ``already_submitted`` 를 붙인다. 그룹의 **어느 행**에 제출 기록이 있어도 참이다.

    대표 id는 근거 순위·마감일로 매번 다시 뽑히므로, 대표 하나만 비교하면 낸 공고가 안 낸 것으로 보인다.
    """
    submitted = submitted_ids(conn)
    for item in items:
        item["already_submitted"] = any(cid in submitted for cid in item.get("ids") or [item["id"]])
    return items


def add_idea(
    conn: sqlite3.Connection,
    label: str,
    contest_id: str | None = None,
    note: str = "",
    base: dt.date | None = None,
) -> dict:
    """아이디어(작품) 등록. 같은 라벨이면 공고 id만 추가한다(재사용 감지용)."""
    ref = (base or util.today()).isoformat()
    tokens = " ".join(sorted(util.name_tokens(label)))
    row = conn.execute("SELECT id, contest_ids FROM idea WHERE lower(label) = lower(?)", (label,)).fetchone()
    if row is None:
        cursor = conn.execute(
            "INSERT INTO idea (label, tokens, contest_ids, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (label, tokens, json.dumps([contest_id] if contest_id else [], ensure_ascii=False), note, ref),
        )
        idea_id = cursor.lastrowid
    else:
        idea_id = row["id"]
        ids = json.loads(row["contest_ids"] or "[]")
        if contest_id and contest_id not in ids:
            ids.append(contest_id)
        conn.execute(
            "UPDATE idea SET tokens = ?, contest_ids = ?, note = COALESCE(NULLIF(?, ''), note) WHERE id = ?",
            (tokens, json.dumps(ids, ensure_ascii=False), note, idea_id),
        )
    conn.commit()
    saved = conn.execute("SELECT * FROM idea WHERE id = ?", (idea_id,)).fetchone()
    return {**dict(saved), "contest_ids": json.loads(saved["contest_ids"] or "[]")}


def ideas(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM idea ORDER BY created_at DESC").fetchall()
    return [{**dict(row), "contest_ids": json.loads(row["contest_ids"] or "[]")} for row in rows]


def _similarity_score(target: set[str], stored: set[str]) -> float:
    """Jaccard + (토큰 2개 이상일 때) 포함관계 점수 중 큰 값.

    내 아이디어를 짧게 등록해두면 긴 설명과의 Jaccard가 낮아 놓치는 문제가 있었다(리뷰에서 실측).
    두 토큰 이상 겹치면 포함관계를 인정해 재현율을 올리고, 토큰 1개짜리는 Jaccard만 쓴다(오탐 방지).
    """
    if not target or not stored:
        return 0.0
    intersection = len(target & stored)
    if not intersection:
        return 0.0
    jaccard = intersection / len(target | stored)
    smallest = min(len(target), len(stored))
    if smallest >= 2 and intersection >= 2:
        return max(jaccard, intersection / smallest)
    return jaccard


def similar_ideas(conn: sqlite3.Connection, text: str, *, threshold: float = 0.5) -> list[dict]:
    """내가 낸 아이디어와 입력 텍스트의 유사도. 짧은 이름도 잡히도록 포함관계를 함께 본다."""
    target = util.name_tokens(text)
    if not target:
        return []
    matches: list[dict] = []
    for idea in ideas(conn):
        stored = set((idea["tokens"] or "").split())
        if not stored:
            continue
        score = _similarity_score(target, stored)
        if score >= threshold:
            matches.append(
                {
                    "id": idea["id"],
                    "label": idea["label"],
                    "score": round(score, 2),
                    "contest_ids": idea["contest_ids"],
                    "note": idea["note"],
                    "created_at": idea["created_at"],
                }
            )
    return sorted(matches, key=lambda item: -item["score"])


def record_run(
    conn: sqlite3.Connection,
    source: str,
    *,
    fetched: int,
    kept: int,
    error: str | None = None,
    base: dt.date | None = None,
) -> None:
    conn.execute(
        "INSERT INTO source_run (source, last_run, fetched, kept, error) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(source) DO UPDATE SET last_run = excluded.last_run, fetched = excluded.fetched, "
        "kept = excluded.kept, error = excluded.error",
        (source, (base or util.today()).isoformat(), fetched, kept, error),
    )
    conn.commit()


def runs(conn: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM source_run ORDER BY source")]


def detail_dates(conn: sqlite3.Connection, *, kinds: tuple[str, ...] = ("announce",)) -> list[dict]:
    """상세 파싱에서 얻은 날짜 언급을 이벤트 후보로 꺼낸다.

    '발표'(announce)만 캘린더 승격 대상이다. 심사·시상은 참고 라벨이라 기본값에서 뺀다.
    """
    rows = conn.execute(
        "SELECT id, name, host, url, detail_json FROM contest WHERE detail_json IS NOT NULL"
    ).fetchall()
    events: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        try:
            detail = json.loads(row["detail_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        for mention in detail.get("date_mentions") or []:
            if mention.get("kind") not in kinds or not mention.get("date"):
                continue
            key = (row["id"], mention["date"], mention["kind"])
            if key in seen:
                continue
            seen.add(key)
            events.append(
                {
                    "contest_id": row["id"],
                    "name": row["name"],
                    "host": row["host"],
                    "url": row["url"],
                    "date": mention["date"],
                    "kind": mention["kind"],
                    "label": mention.get("label"),
                    "evidence": mention.get("evidence"),
                }
            )
    return sorted(events, key=lambda event: (event["date"], event["name"]))
