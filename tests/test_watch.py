"""범용 감시(watch) 검증 — 레지스트리·URL diff·공모전 일정·검색 감시. 네트워크는 쓰지 않는다."""

from __future__ import annotations

import datetime as dt
import json

from contest_mcp import db, watch
from contest_mcp.http import Fetcher

BASE = dt.date(2026, 11, 12)

PAGE = """
<html><body>
<div>2026 대국민 아이디어 공모전 참가 안내</div>
<div>2026 대국민 아이디어 공모전 수상자 발표 (2026.12.05)</div>
<div>2026 아이디어 공모전 발표심사 안내</div>
</body></html>
"""

PAGE_NEW = PAGE.replace("</body>", "<div>최종 수상작 발표 — 대상 1팀 (2026.12.12)</div></body>")


class FakeFetcher(Fetcher):
    """URL -> HTML 고정 응답. 실패를 흉내내려면 페이지를 넣지 않는다."""

    def __init__(self, pages: dict[str, str]):
        super().__init__()
        self.pages = pages

    def get(self, url: str, headers: dict[str, str] | None = None) -> str:
        if url not in self.pages:
            raise RuntimeError(f"페이지 없음: {url}")
        return self.pages[url]


def _blank() -> dict:
    return {"version": 2, "targets": [], "last_run": None, "last_failures": []}


def _save(tmp_path, *targets: tuple[watch.Kind, str], **kwargs):
    state = _blank()
    for kind, value in targets:
        watch.add_target(state, kind, value, **kwargs)
    path = tmp_path / "watch.json"
    watch.save_state(state, path)
    return path


# ------------------------------------------------------------------ 파싱
def test_lines_of_splits_blocks_and_drops_scripts():
    html = "<script>var x=1</script><div>짧음</div><p>2026 공모전 결과 발표 안내</p>"
    assert watch.lines_of(html) == ["2026 공모전 결과 발표 안내"]


def test_url_hits_use_default_result_words():
    hits = watch.url_hits(PAGE, None)
    assert any("수상자 발표" in line for line in hits)
    # '발표심사'는 결과 소식이 아니다(기본 매칭에 '발표'를 넣지 않은 이유)
    assert not any("발표심사" in line for line in hits)
    assert hits[next(iter(hits))]["date"]


def test_url_hits_respect_custom_match():
    hits = watch.url_hits(PAGE, r"참가 안내")
    assert list(hits) == ["2026 대국민 아이디어 공모전 참가 안내"]


# ------------------------------------------------------------------ 레지스트리
def test_add_target_is_idempotent_and_updatable():
    state = _blank()
    watch.add_target(state, "url", "https://example.com/n", match="수상")
    watch.add_target(state, "url", "https://example.com/n", match="결과", label="주최 공지")
    assert len(state["targets"]) == 1
    assert state["targets"][0]["match"] == "결과"
    assert state["targets"][0]["label"] == "주최 공지"


def test_remove_target_by_id_and_index():
    state = _blank()
    watch.add_target(state, "query", "AI")
    watch.add_target(state, "url", "https://example.com/a")
    assert watch.remove_target(state, "1") is True
    assert [t["id"] for t in state["targets"]] == ["url:https://example.com/a"]
    assert watch.remove_target(state, "url:https://example.com/a") is True
    assert watch.remove_target(state, "없는값") is False


def test_list_targets_shows_counts():
    state = _blank()
    watch.add_target(state, "contest", "wevity:1", label="내 공고")
    rows = watch.list_targets(state)
    assert rows[0]["index"] == 1
    assert rows[0]["kind"] == "contest"
    assert rows[0]["keys"] == 0


# ------------------------------------------------------------------ 점검
def test_no_targets_returns_note(tmp_path):
    report = watch.check(fetcher=FakeFetcher({}), state_path=tmp_path / "watch.json")
    assert report["new"] == []
    assert report["checked"] == 0
    assert "등록된 감시 대상이 없습니다" in report["note"]


def test_url_baseline_then_new_then_deduped(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("url", url))
    first = watch.check(fetcher=FakeFetcher({url: PAGE}), state_path=path)
    assert first["new"] == []
    assert first["baselined"] == [f"url:{url}"]

    second = watch.check(fetcher=FakeFetcher({url: PAGE_NEW}), state_path=path)
    assert [item["title"] for item in second["new"]] == ["최종 수상작 발표 — 대상 1팀 (2026.12.12)"]
    assert second["new"][0]["kind"] == "url"

    third = watch.check(fetcher=FakeFetcher({url: PAGE_NEW}), state_path=path)
    assert third["new"] == []


def test_baseline_flag_silences_existing_changes(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("url", url))
    watch.check(fetcher=FakeFetcher({url: PAGE}), state_path=path)
    changed = FakeFetcher({url: PAGE_NEW})
    assert len(watch.check(fetcher=changed, state_path=path)["new"]) == 1
    reset = watch.check(fetcher=changed, state_path=path, baseline=True)
    assert reset["new"] == []
    assert reset["baselined"] == [f"url:{url}"]


def test_contest_target_reports_schedule_change(tmp_path, monkeypatch):
    path = _save(tmp_path, ("contest", "contestkorea:1"))
    mentions = {"심사 2026-11-02": {"title": "심사 2026-11-02", "url": "https://example.com/1"}}

    def fake_detail(fetcher, conn, ident):
        return dict(mentions), "https://example.com/1"

    monkeypatch.setattr(watch, "detail_hits", fake_detail)
    assert watch.check(fetcher=FakeFetcher({}), state_path=path)["new"] == []

    mentions["발표 2026-12-05"] = {"title": "발표 2026-12-05", "url": "https://example.com/1"}
    fresh = watch.check(fetcher=FakeFetcher({}), state_path=path)["new"]
    assert [item["title"] for item in fresh] == ["발표 2026-12-05"]
    assert fresh[0]["kind"] == "contest"


def test_query_target_alerts_on_new_contest(tmp_path):
    conn = db.connect(tmp_path / "t.sqlite")

    def rec(key, name):
        return {
            "source": "wevity",
            "key": key,
            "name": name,
            "host": "주최",
            "url": f"https://example.com/{key}",
            "apply_start": None,
            "apply_end": "2026-12-20",
            "apply_end_basis": "list",
            "status_raw": "접수중",
            "views": 10,
            "field": None,
            "eligibility": None,
            "region": None,
            "prize": None,
        }

    db.upsert_many(conn, [rec("1", "AI 공모전 A")], BASE)
    path = _save(tmp_path, ("query", "AI"))
    assert watch.check(fetcher=FakeFetcher({}), conn=conn, state_path=path)["new"] == []

    db.upsert_many(conn, [rec("2", "AI 공모전 B"), rec("3", "요리 공모전")], BASE)
    fresh = watch.check(fetcher=FakeFetcher({}), conn=conn, state_path=path)["new"]
    assert [item["title"] for item in fresh] == ["AI 공모전 B"]
    assert fresh[0]["kind"] == "query"
    conn.close()


def test_all_targets_failing_is_flagged(tmp_path):
    path = _save(tmp_path, ("url", "https://example.com/broken"))
    report = watch.check(fetcher=FakeFetcher({}), state_path=path)
    assert report["failures"]
    assert report["all_failed"] is True


def test_state_survives_broken_json(tmp_path):
    path = tmp_path / "watch.json"
    path.write_text("{not json", encoding="utf-8")
    assert watch.load_state(path)["targets"] == []


def test_detail_hits_drop_site_chrome_mentions(monkeypatch):
    """공고 페이지에 섞인 다른 공모전 배너 일정은 감시 대상이 아니다."""
    from contest_mcp import detail

    monkeypatch.setattr(db, "get", lambda conn, ident: {"url": "https://example.com/view/1"})
    monkeypatch.setattr(
        detail,
        "fetch_and_parse",
        lambda fetcher, url: {
            "date_mentions": [
                {"label": "발표", "date": "2026-11-27", "evidence": "발표 11/27일로 연기] 문화·관광 D-13 접수중"},
                {"label": "심사", "date": "2026-11-02", "evidence": "심사기간 2026.11.02 ~ 2026.11.30 대회지역 온라인"},
            ]
        },
    )
    mentions, url = watch.detail_hits(FakeFetcher({}), conn=object(), ident="contestkorea:1")
    assert list(mentions) == ["심사 2026-11-02"]
    assert url == "https://example.com/view/1"


def test_saved_state_is_json_readable(tmp_path):
    path = _save(tmp_path, ("query", "AI"))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 2
    assert data["targets"][0]["id"] == "query:AI"


# ------------------------------------------------------------------ 게시판(board) 감시
BOARD_PAGE = """
<html><body>
<nav><a href="/">홈</a> | 공지사항</nav>
<table>
<tr><th>번호</th><th>제목</th><th>작성자</th><th>날짜</th><th>조회</th></tr>
<tr><td>11</td><td><a href="javascript:void(0);">2026 대국민 아이디어 공모전 심사 결과 안내</a></td><td>운영</td><td>2026.12.05</td><td>120</td></tr>
<tr><td>10</td><td><a href="/bbs/view.php?id=10">2026 서울교육 AI 활용 공모전 참가 안내</a></td><td>운영</td><td>2026.11.01</td><td>99</td></tr>
</table>
</body></html>
"""

BOARD_PAGE_NEW = BOARD_PAGE.replace(
    "</table>",
    "<tr><td>12</td><td><a href=\"/bbs/view.php?id=12&amp;page=1\">"
    "2026 서울교육 AI 활용 공모전 수상자 발표</a></td><td>운영</td>"
    "<td>2026.12.20</td><td>321</td></tr>"
    "<tr><td>13</td><td><a href=\"/bbs/view.php?id=13\">"
    "2026 대국민 아이디어 공모전 최종 수상작 발표</a></td><td>운영</td>"
    "<td>2026.12.24</td><td>12</td></tr></table>",
)


def _rec(key: str, name: str) -> dict:
    return {
        "source": "wevity",
        "key": key,
        "name": name,
        "host": "주최",
        "url": f"https://example.com/{key}",
        "apply_end": "2026-12-20",
        "apply_end_basis": "list",
    }


def test_board_hits_group_row_title_date_link():
    hits = watch.board_hits(BOARD_PAGE_NEW, base_url="https://example.com/notice")
    title = "2026 서울교육 AI 활용 공모전 수상자 발표"
    by_title = {item["title"]: item for item in hits.values()}
    assert by_title[title]["date"] == "2026.12.20"
    assert by_title[title]["url"] == "https://example.com/bbs/view.php?id=12&page=1"
    # javascript: 링크는 글 링크가 아니다 → 게시판 주소로 대체
    js = "2026 대국민 아이디어 공모전 심사 결과 안내"
    assert by_title[js]["url"] == "https://example.com/notice"
    assert not any("참가 안내" in item["title"] for item in hits.values())


def test_board_hits_prefer_anchor_text_over_mobile_duplicate():
    """제목 칸 안에 모바일용 작성자·날짜가 중복으로 들어 있어도 앵커 글자를 제목으로 쓴다."""
    html = (
        "<table><tr><td>1</td><td class=\"td_subject\">"
        "<a class=\"bo_cate_link\" href=\"/bbs?sca=알림\">알림</a>"
        "<div class=\"bo_tit\"><a href=\"/bbs?wr_id=196\"> 2026 대구 기후·환경 AI 활용대회 수상자 발표 </a>"
        "<div class=\"td_mobile\"><ul><li>탄소중립지원센터</li><li>2026-12-18</li></ul></div></div>"
        "</td></tr></table>"
    )
    hits = watch.board_hits(html, "https://example.com/bbs")
    title = "2026 대구 기후·환경 AI 활용대회 수상자 발표"
    assert list(hits.values()) == [
        {"title": title, "date": "2026.12.18", "url": "https://example.com/bbs?wr_id=196"}
    ]


def test_board_hits_respect_custom_match():
    hits = watch.board_hits(BOARD_PAGE, match="참가 안내")
    assert [item["title"] for item in hits.values()] == ["2026 서울교육 AI 활용 공모전 참가 안내"]


def test_board_target_reports_new_row_with_date(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    first = watch.check(fetcher=FakeFetcher({url: BOARD_PAGE}), state_path=path)
    assert first["new"] == []
    second = watch.check(fetcher=FakeFetcher({url: BOARD_PAGE_NEW}), state_path=path)
    titles = [item["title"] for item in second["new"]]
    assert "2026 서울교육 AI 활용 공모전 수상자 발표" in titles
    hit = next(item for item in second["new"] if item["title"].startswith("2026 서울교육"))
    assert hit["kind"] == "board"
    assert hit["date"] == "2026.12.20"
    assert second["new"] and all(item["kind"] == "board" for item in second["new"])


def test_board_new_post_is_tagged_with_pending_submission(tmp_path):
    conn = db.connect(tmp_path / "t.sqlite")
    db.upsert_many(
        conn,
        [
            _rec("1", "2026 서울교육 AI 활용 공모전"),
            _rec("2", "2026 대국민 아이디어 공모전"),
        ],
        BASE,
    )
    db.set_state(conn, "wevity:1", "submitted", base=BASE, result="pending")
    db.set_state(conn, "wevity:2", "submitted", base=BASE, result="lost")
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    watch.check(fetcher=FakeFetcher({url: BOARD_PAGE}), conn=conn, state_path=path)
    fresh = watch.check(fetcher=FakeFetcher({url: BOARD_PAGE_NEW}), conn=conn, state_path=path)["new"]
    by_title = {item["title"]: item for item in fresh}
    mine = by_title["2026 서울교육 AI 활용 공모전 수상자 발표"]["my_contest"]
    assert mine["id"] == "wevity:1" and mine["result"] == "pending"
    # 결과가 이미 나온(lost) 제출건은 '결과 대기 후보'로 붙이지 않는다.
    assert "my_contest" not in by_title["2026 대국민 아이디어 공모전 최종 수상작 발표"]
    conn.close()


def test_contest_hit_tags_own_pending_submission(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.sqlite")
    db.upsert_many(conn, [_rec("1", "2026 서울교육 AI 활용 공모전")], BASE)
    db.set_state(conn, "wevity:1", "submitted", base=BASE)
    path = _save(tmp_path, ("contest", "wevity:1"))
    mentions: dict = {"심사 2026-11-02": {"title": "심사 2026-11-02", "url": "https://example.com/1"}}

    def fake_detail(fetcher, c, ident):
        return dict(mentions), "https://example.com/1"

    monkeypatch.setattr(watch, "detail_hits", fake_detail)
    watch.check(fetcher=FakeFetcher({}), conn=conn, state_path=path)
    mentions["발표 2026-12-05"] = {"title": "발표 2026-12-05", "url": "https://example.com/1"}
    fresh = watch.check(fetcher=FakeFetcher({}), conn=conn, state_path=path)["new"]
    assert fresh[0]["my_contest"]["id"] == "wevity:1"
    conn.close()


def test_insecure_is_per_target_flag_only_for_url_and_board(tmp_path):
    state = _blank()
    watch.add_target(state, "board", "https://selfsigned.example/board", insecure=True)
    watch.add_target(state, "query", "AI", insecure=True)
    rows = watch.list_targets(state)
    assert rows[0]["insecure"] is True
    assert rows[1]["insecure"] is False


def test_insecure_target_relaxes_fetcher_host(tmp_path):
    url = "https://selfsigned.example/board"
    state = _blank()
    watch.add_target(state, "board", url, insecure=True)
    path = tmp_path / "watch.json"
    watch.save_state(state, path)
    fetcher = FakeFetcher({url: BOARD_PAGE})
    watch.check(fetcher=fetcher, state_path=path)
    assert "selfsigned.example" in fetcher.insecure_hosts


def test_secure_target_does_not_touch_fetcher_allowlist(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    fetcher = FakeFetcher({url: BOARD_PAGE})
    watch.check(fetcher=fetcher, state_path=path)
    assert "example.com" not in fetcher.insecure_hosts


def test_cli_watch_add_board_insecure(tmp_path, monkeypatch):
    from contest_mcp import cli

    watch_path = tmp_path / "watch.json"
    monkeypatch.setenv("CONTEST_MCP_WATCH", str(watch_path))
    monkeypatch.setenv("CONTEST_MCP_DB", str(tmp_path / "db.sqlite"))
    code = cli.main(
        ["watch", "--add-board", "https://selfsigned.example/board", "--insecure", "--label", "공지"]
    )
    assert code == 0
    saved = watch.load_state(watch_path)
    target = saved["targets"][-1]
    assert target["kind"] == "board" and target["insecure"] is True and target["label"] == "공지"


def _same_title_row(href, date):
    return f'<tr><td><a href="{href}">수상자 발표 안내</a></td><td>{date}</td></tr>'


def test_board_watch_distinguishes_same_title_posts(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    old = _same_title_row("/view?id=1", "2026.12.20")
    new = _same_title_row("/view?id=2", "2026.12.20")
    assert watch.check(fetcher=FakeFetcher({url: old}), state_path=path)["new"] == []
    report = watch.check(fetcher=FakeFetcher({url: old + new}), state_path=path)
    assert [item["url"] for item in report["new"]] == ["https://example.com/view?id=2"]
    assert report["targets"][0]["items"] == 2
    assert watch.check(fetcher=FakeFetcher({url: new + old}), state_path=path)["new"] == []


def test_board_watch_distinguishes_linkless_posts_by_date(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    old = _same_title_row("javascript:void(0);", "2026.12.20")
    new = _same_title_row("javascript:void(0);", "2026.12.21")
    assert watch.check(fetcher=FakeFetcher({url: old}), state_path=path)["new"] == []
    report = watch.check(fetcher=FakeFetcher({url: old + new}), state_path=path)
    assert [item["date"] for item in report["new"]] == ["2026.12.21"]


def test_board_watch_migrates_legacy_title_key(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    state = watch.load_state(path)
    state["targets"][0]["keys"] = ["수상자 발표 안내"]
    watch.save_state(state, path)
    old = _same_title_row("/view?id=1", "2026.12.20")
    new = _same_title_row("/view?id=2", "2026.12.21")
    assert watch.check(fetcher=FakeFetcher({url: old}), state_path=path)["new"] == []
    report = watch.check(fetcher=FakeFetcher({url: new + old}), state_path=path)
    assert [item["url"] for item in report["new"]] == ["https://example.com/view?id=2"]


def test_board_legacy_ambiguous_title_reports_both_rows(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    state = watch.load_state(path)
    state["targets"][0]["keys"] = ["수상자 발표 안내"]
    watch.save_state(state, path)
    page = _same_title_row("/view?id=1", "2026.12.20") + _same_title_row("/view?id=2", "2026.12.21")
    assert len(watch.check(fetcher=FakeFetcher({url: page}), state_path=path)["new"]) == 2
    assert watch.check(fetcher=FakeFetcher({url: page}), state_path=path)["new"] == []

def test_board_watch_uses_subject_url_not_title_edits(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    old = _same_title_row("/view?id=1", "2026.12.20")
    new = old.replace("수상자 발표 안내", "수정된 수상자 발표 안내").replace("12.20", "12.21")
    assert watch.check(fetcher=FakeFetcher({url: old}), state_path=path)["new"] == []
    assert watch.check(fetcher=FakeFetcher({url: new}), state_path=path)["new"] == []


def test_board_legacy_unmatched_title_is_not_carried_forward(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    state = watch.load_state(path)
    state["targets"][0]["keys"] = ["수상자 발표 안내"]
    watch.save_state(state, path)
    other = _same_title_row("/view?id=3", "2026.12.20").replace("수상자 발표 안내", "공모전 선정 결과 안내")
    watch.check(fetcher=FakeFetcher({url: other}), state_path=path)
    new = _same_title_row("/view?id=9", "2026.12.21")
    report = watch.check(fetcher=FakeFetcher({url: new}), state_path=path)
    assert [item["url"] for item in report["new"]] == ["https://example.com/view?id=9"]
    assert "수상자 발표 안내" not in watch.load_state(path)["targets"][0]["keys"]


def test_board_legacy_migration_preserves_absent_modern_keys(tmp_path):
    url = "https://example.com/notice"
    path = _save(tmp_path, ("board", url))
    old = _same_title_row("/view?id=1", "2026.12.20")
    linkless = _same_title_row("javascript:void(0);", "2026.12.21")
    watch.check(fetcher=FakeFetcher({url: old + linkless}), state_path=path)
    state = watch.load_state(path)
    state["targets"][0]["keys"].append("이전 공모전 발표 안내")
    watch.save_state(state, path)
    watch.check(fetcher=FakeFetcher({url: ""}), state_path=path)
    assert "이전 공모전 발표 안내" not in watch.load_state(path)["targets"][0]["keys"]
    assert watch.check(fetcher=FakeFetcher({url: old + linkless}), state_path=path)["new"] == []
