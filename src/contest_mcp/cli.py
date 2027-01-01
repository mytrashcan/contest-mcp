"""MCP 없이 쓰는 CLI (서버 디버깅·cron·수동 점검용)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

from . import attachments, db, detail, eligibility, ics, profile, reuse, util, watch
from . import digest as digest_report
from .http import Fetcher
from .server import db_path, refresh_sources


def _open():
    return db.connect(db_path())


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _dday_label(item: dict) -> str:
    """마감일이 없거나 해석 불가한 공고도 출력이 죽지 않게 한다."""
    return util.dday_label(item.get("dday"))


def cmd_refresh(args: argparse.Namespace) -> int:
    sources = [s.strip() for s in args.sources.split(",") if s.strip()] if args.sources else None
    report = refresh_sources(sources, max_pages=args.pages)
    if args.json:
        _print_json(report)
        return 0
    print(f"[{report['date']}] 전체 {report['total']}건 / 마감 전 {report['open']}건")
    for name, result in report["sources"].items():
        if "error" in result:
            print(f"  - {name}: 실패 {result['error']}")
        else:
            print(f"  - {name}: {result['fetched']}건 (신규 {result['new']}, 갱신 {result['updated']})")
    for warning in report.get("warnings", []):
        print(f"  ! {warning}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        items = db.search(
            conn,
            query=args.query,
            field=args.field,
            region=args.region,
            dday_max=args.dday,
            status=args.status,
            limit=args.limit,
            sort=args.sort,
        )
        submitted = db.submitted_ids(conn)
    finally:
        conn.close()
    if args.json:
        _print_json(items)
        return 0
    if not items:
        print("조건에 맞는 공고가 없습니다.")
        if args.region:
            print("  지역 값은 상세 표의 '대회지역'에서만 채웁니다 — 지역 정보가 없는 소스는 결과에서 빠집니다.")
        return 0
    for item in items:
        dday = util.dday_label(item["dday"])
        flag = " [제출함]" if submitted.intersection(item["ids"]) else ""
        views = f" 조회 {item['views']:,}" if item.get("views") else ""
        print(f"{dday:>6} {item['apply_end'] or '날짜없음'} | {item['name'][:60]}")
        print(f"       {item['host'] or '-'} · {'/'.join(item['sources'])}{views}{flag}")
        print(f"       {item['url']}")
    print(f"\n총 {len(items)}건")
    return 0


def cmd_detail(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        item = db.get(conn, args.ident)
        if item is None:
            print(f"공고를 찾을 수 없음: {args.ident}", file=sys.stderr)
            return 1
        parsed = detail.fetch_and_parse(Fetcher(), item["url"])
        if args.attachments and parsed.get("attachments"):
            fetcher = Fetcher()
            results = []
            texts: list[str] = []
            for link in parsed["attachments"][:2]:
                got = attachments.text_of(fetcher, link)
                results.append(got)
                if got["text"]:
                    texts.append(got["text"])
                    detail.enrich_with_text(parsed, got["text"])
            parsed["attachment_results"] = [
                {key: got[key] for key in ("name", "ext", "method", "chars", "error")} for got in results
            ]
            if texts:
                # 재출품 조항·유의사항은 첨부에만 있는 경우가 많아 앞부분을 보관한다(8천 자 상한).
                parsed["attachment_text"] = "\n".join(texts)[:8000]
        # 이번에 첨부를 받지 않았으면(또는 못 받았으면) 전에 받아 둔 첨부 내용을 유지한다.
        detail.carry_attachment_text(parsed, item.get("detail"))
        db.save_detail(conn, item["id"], parsed, apply_end=parsed.get("deadline_from_detail"))
    finally:
        conn.close()
    if args.json:
        _print_json({**item, "detail": parsed})
        return 0
    print(f"{item['name']}\n{item['host'] or '-'} · {item['url']}")
    region_value = item.get("region") or parsed.get("region")
    region_text = f" · 지역 {region_value}" if region_value else ""
    print(
        f"마감 {item['apply_end'] or '미상'} ({util.dday_label(item['dday'])})"
        f"{region_text} · 출처 {'/'.join(item['sources'])}"
    )
    if parsed.get("summary"):
        print(f"\n요약: {parsed['summary']}")
    print(f"\n확인된 항목 ({len(parsed['fields'])}):")
    for key, info in parsed["fields"].items():
        print(f"  [{key}] {info['evidence'][:150]}")
    if parsed["missing"]:
        print(f"\n원문에서 못 찾은 항목: {', '.join(parsed['missing'])}")
    if parsed.get("date_mentions"):
        print("\n발표·심사 관련 날짜 언급:")
        for mention in parsed["date_mentions"][:5]:
            print(f"  {mention['date']} {mention['label']} — {mention['evidence'][:90]}")
    return 0


def cmd_deadlines(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        items = db.search(conn, dday_max=args.days, status="open", limit=200, include_undated=False)
        announcements = []
        if not args.no_announce:
            today = util.today()
            horizon = (today + dt.timedelta(days=args.days)).isoformat()
            announcements = [
                event
                for event in db.detail_dates(conn, kinds=("announce",))
                if today.isoformat() <= event["date"] <= horizon
            ]
    finally:
        conn.close()
    if args.ics:
        events = [
            {
                "date": item["apply_end"],
                "summary": f"[마감] {item['name']}",
                "description": f"{item['host']} · {_dday_label(item)} · {'/'.join(item['sources'])}",
                "url": item["url"],
            }
            for item in items
            if item["apply_end"]
        ]
        events += [
            {
                "date": event["date"],
                "summary": f"[발표?] {event['name']}",
                "description": f"{event['host'] or ''} · 원문 언급: {event['evidence'] or ''}".strip(),
                "url": event["url"],
                "uid": f"announce-{event['contest_id']}-{event['date']}",
            }
            for event in announcements
        ]
        path = ics.write(events, args.ics)
        dated = len(items) - sum(1 for item in items if not item["apply_end"])
        print(f"ICS 저장: {path} (마감 {dated}건 + 발표 추정 {len(announcements)}건)")
        return 0
    for item in items:
        print(f"{_dday_label(item):>5} {item['apply_end'] or '날짜없음'} | {item['name'][:60]}")
    if announcements:
        print("\n발표일(원문 추정):")
        for event in announcements:
            print(f"  {event['date']} {event['name'][:50]} — {(event['evidence'] or '')[:60]}")
    print(f"\n{args.days}일 내 마감 {len(items)}건 / 발표 추정 {len(announcements)}건")
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        report = digest_report.build(conn, days=args.days, limit=args.limit, use_profile=not args.no_profile)
    finally:
        conn.close()
    if args.json:
        _print_json(report)
        return 0
    print(report["text"])
    return 0


def cmd_changes(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        rows = db.changes(conn, days=args.days)
    finally:
        conn.close()
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print(f"최근 {args.days}일 변경 없음")
        return 0
    labels = {"apply_end": "마감", "apply_start": "접수시작", "prize": "시상", "name": "제목"}
    for row in rows:
        print(f"[{row['seen_at']}] {labels.get(row['field'], row['field'])}: "
              f"{row['old_value']} → {row['new_value']}")
        print(f"    {row['name'] or row['contest_id']}  {row['url'] or ''}")
    print(f"\n총 {len(rows)}건")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        item = db.get(conn, args.ident)
        if item is None:
            print(f"공고를 찾을 수 없음: {args.ident}", file=sys.stderr)
            return 1
        if not item.get("detail"):
            parsed = detail.fetch_and_parse(Fetcher(), item["url"])
            db.save_detail(conn, item["id"], parsed, apply_end=parsed.get("deadline_from_detail"))
            item["detail"] = parsed
    finally:
        conn.close()
    detail_data = item.get("detail") or {}
    fields = detail_data.get("fields") or {}
    parts = [fields[key]["evidence"] for key in ("eligibility", "award", "submission") if key in fields]
    parts.append(detail_data.get("summary") or "")
    text = " ".join(part for part in parts if part)
    user_profile = profile.load()
    result = eligibility.check(text, user_profile)
    if args.json:
        _print_json({**result, "profile": user_profile, "name": item["name"]})
        return 0
    print(f"{item['name']}\n{item['url']}")
    if not user_profile:
        print("! 프로필 없음 → ~/.contest-mcp/profile.json 을 만들면 판정이 채워집니다")
    print(f"\n종합: {result['overall']}")
    for axis in result["axes"]:
        mark = {"pass": "O", "fail": "X", "unknown": "?"}[axis["verdict"]]
        print(f"  [{mark}] {axis['axis']}: {axis['reason']}")
        if axis["evidence"]:
            print(f"      근거: {axis['evidence'][:120]}")
    print(f"\n{result['note']}")
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        item = None
        if args.ident:
            item = db.get(conn, args.ident)
        if item is None and args.name:
            # 수집 소스에 없는 공고(공기업·지자체 자체 접수)는 이름만 주면 직접 등록한다.
            try:
                new_id = db.add_manual_contest(
                    conn,
                    args.name,
                    host=args.host,
                    url=args.url,
                    apply_end=args.apply_end,
                )
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            item = db.get(conn, new_id)
        if item is None:
            if not args.ident:
                print("공고 id 또는 --name 이 필요합니다.", file=sys.stderr)
                return 2
            hint = "" if args.name else " (소스에 없는 공고면 --name 으로 직접 등록)"
            print(f"공고를 찾을 수 없음: {args.ident}{hint}", file=sys.stderr)
            return 1
        db.set_state(
            conn,
            item["id"],
            args.state,
            args.note or "",
            submitted_at=args.submitted_at,
            channel=args.channel,
            proof=args.proof,
            proof_path=args.proof_path,
            result=args.result,
            result_note=args.result_note,
        )
        row = next((r for r in db.my_list(conn, args.state) if r["contest_id"] == item["id"]), {})
    finally:
        conn.close()
    print(f"{item['name']} → {args.state}")
    if args.json:
        _print_json(row)
    return 0


def cmd_my_list(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        rows = db.my_list(conn, args.state, missing_proof=args.missing_proof)
    finally:
        conn.close()
    if args.json:
        _print_json(rows)
        return 0
    labels = {"submitted": "제출", "dropped": "폐기", "skip": "관심없음"}
    for row in rows:
        proof = {"yes": "증빙O", "no": "증빙X"}.get(row["proof"] or "", "증빙?")
        result = row["result"] or "-"
        print(f"[{labels.get(row['state'], row['state'])}] {row['name'] or row['contest_id']}")
        print(f"    제출 {row['submitted_at'] or '-'} · 경로 {row['channel'] or '-'} · {proof} · 결과 {result}"
              f"{' · ' + row['note'] if row['note'] else ''}")
        if row.get("result_note"):
            print(f"    {row['result_note']}")
    print(f"\n총 {len(rows)}건")
    return 0


def cmd_idea(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        if args.action == "add":
            idea = db.add_idea(conn, args.label, args.contest_id, args.note or "")
            print(f"등록: {idea['label']} (id {idea['id']}, 공고 {idea['contest_ids']})")
        else:
            rows = db.ideas(conn)
            for row in rows:
                print(f"[{row['id']}] {row['label']} — 공고 {row['contest_ids']} {row['note'] or ''}")
            print(f"\n총 {len(rows)}건")
    finally:
        conn.close()
    return 0


def cmd_reuse(args: argparse.Namespace) -> int:
    conn = _open()
    try:
        item = db.get(conn, args.ident)
        if item is None:
            print(f"공고를 찾을 수 없음: {args.ident}", file=sys.stderr)
            return 1
        old = item.get("detail")
        if not reuse.body_scanned(old):  # 이전 버전 캐시는 본문 조항이 없다 → 다시 받는다
            try:
                parsed = detail.fetch_and_parse(Fetcher(), item["url"])
            except Exception:
                if not old:
                    raise
            else:
                if old and old.get("attachment_text"):
                    parsed["attachment_text"] = old["attachment_text"]
                db.save_detail(conn, item["id"], parsed, apply_end=parsed.get("deadline_from_detail"))
                item["detail"] = parsed
        detail_data = item.get("detail") or {}
        report = reuse.check(
            conn,
            reuse.text_for(detail_data),
            idea_label=args.idea,
            body_scanned=reuse.body_scanned(detail_data),
        )
    finally:
        conn.close()
    if args.json:
        _print_json(report)
        return 0
    print(f"{item['name']}")
    print(f"판정: {report['verdict']} — {report['reason']}")
    for clause in report["clauses"]:
        print(f"  조항 [{clause['pattern']}]: {clause['evidence'][:110]}")
    for idea in report["similar_ideas"]:
        print(f"  유사 아이디어 {idea['score']}: {idea['label']} (공고 {idea['contest_ids']})")
    return 0


def _watch_add_targets(args: argparse.Namespace, state: dict) -> list[str]:
    added: list[str] = []
    if args.add_url:
        watch.add_target(
            state, "url", args.add_url, match=args.match, label=args.label, insecure=args.insecure
        )
        added.append(watch.target_id("url", args.add_url))
    if args.add_board:
        watch.add_target(
            state, "board", args.add_board, match=args.match, label=args.label, insecure=args.insecure
        )
        added.append(watch.target_id("board", args.add_board))
    if args.add_contest:
        for ident in [item.strip() for item in args.add_contest.split(",") if item.strip()]:
            watch.add_target(state, "contest", ident, label=args.label)
            added.append(watch.target_id("contest", ident))
    if args.add_query:
        for query in [item.strip() for item in args.add_query.split(",") if item.strip()]:
            watch.add_target(state, "query", query, label=args.label)
            added.append(watch.target_id("query", query))
    if args.from_my_submissions:
        conn = _open()
        try:
            rows = db.my_list(conn, state="submitted")
        finally:
            conn.close()
        for row in rows:
            ident = row["contest_id"]
            # URL이 DB에 있는 공고만 '공모전 감시'로 등록된다(사이트 무관, 원문 일정 감시).
            if row.get("url"):
                watch.add_target(state, "contest", ident)
                added.append(watch.target_id("contest", ident))
    return added


def _print_watch_targets(rows: list[dict]) -> None:
    if not rows:
        print("등록된 감시 대상이 없습니다 — --add-url · --add-contest · --add-query 로 추가하세요.")
        return
    for row in rows:
        label = f" [{row['label']}]" if row.get("label") else ""
        match = f" match={row['match']}" if row.get("match") else ""
        insecure = " insecure" if row.get("insecure") else ""
        print(f"{row['index']:>2}. {row['kind']}{label} {row['value']}")
        print(f"    저장 {row['keys']}건{match}{insecure}")


def cmd_watch(args: argparse.Namespace) -> int:
    state = watch.load_state()

    if args.list:
        rows = watch.list_targets(state)
        if args.json:
            _print_json(rows)
        else:
            _print_watch_targets(rows)
        return 0

    if args.remove:
        removed = watch.remove_target(state, args.remove)
        watch.save_state(state)
        if args.json:
            _print_json({"removed": removed})
        else:
            print("삭제했습니다: " + args.remove if removed else "그런 감시 대상이 없습니다: " + args.remove)
        return 0 if removed else 1

    added = _watch_add_targets(args, state)
    if added:
        watch.save_state(state)
        rows = watch.list_targets(state)
        if args.json:
            _print_json({"added": added, "targets": rows})
            return 0
        print(f"감시 대상 {len(added)}건 등록 — 이제 `watch`로 1회 점검하면 기준선이 잡힙니다.")
        _print_watch_targets(rows)
        return 0

    if args.refresh:
        refresh_report = refresh_sources(max_pages=args.pages)
        if not args.json:
            print(f"[{refresh_report['date']}] 수집 {refresh_report['total']}건 / 마감 전 {refresh_report['open']}건")

    only = [item.strip() for item in args.only.split(",") if item.strip()] if args.only else None
    conn = _open()
    try:
        report = watch.check(fetcher=Fetcher(), conn=conn, only=only, baseline=args.baseline)
    finally:
        conn.close()
    if args.json:
        _print_json(report)
        return 0

    new = report["new"]
    if not new:
        if args.quiet:
            # 크론용: 새 소식도 없고 전부 죽은 것도 아니면 침묵한다.
            if report["all_failed"]:
                print("⚠️ 공모전 감시 실패 — 모든 대상 접속 불가: " + ", ".join(report["failures"]))
            return 0
        if report.get("note"):
            print(report["note"])
            return 0
        print(f"새 소식 없음 — 감시 대상 {report['checked']}개 점검")
        for ident in report["baselined"]:
            print(f"  기준선 저장: {ident}")
        for name in report["failures"]:
            print(f"  ! 확인 실패 {name}")
        if report["all_failed"]:
            print("⚠️ 모든 대상 접속 실패 — 감시가 비어 있습니다")
        return 0

    print(f"🎯 공모전 새 소식 {len(new)}건")
    for item in new[:12]:
        head = f"[{item['kind']}" + (f" · {item['label']}" if item.get("label") else "") + "]"
        stamp = ""
        if item.get("date"):
            # 검색 감시의 date는 마감일이다 — 발표일로 오해하지 않게 라벨을 붙인다.
            stamp = f" (마감 {item['date']})" if item.get("kind") == "query" else f" ({item['date']})"
        print(f"{head} {item['title']}{stamp}")
        if item.get("evidence"):
            print(f"  근거: {item['evidence']}")
        mine = item.get("my_contest")
        if mine:
            print(f"  내 제출건 후보: {mine.get('name') or mine.get('id')} (결과 {mine.get('result')})")
        if item.get("url"):
            print(f"  {item['url']}")
    for name in report["failures"]:
        print(f"  ! 확인 실패 {name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="contest", description="contest-mcp CLI")
    parser.add_argument("--json", action="store_true", help="JSON으로 출력")
    sub = parser.add_subparsers(dest="command", required=True)

    refresh = sub.add_parser("refresh", help="소스에서 목록 수집")
    refresh.add_argument("--sources", help="쉼표 구분 (wevity,thinkgood,allcon)")
    refresh.add_argument("--pages", type=int, default=5, help="소스별 최대 페이지")
    refresh.set_defaults(func=cmd_refresh)

    search = sub.add_parser("search", help="공고 검색")
    search.add_argument("--query")
    search.add_argument("--field")
    search.add_argument("--region")
    search.add_argument("--dday", type=int, default=45)
    search.add_argument("--status", default="open", choices=["open", "upcoming", "all"])
    search.add_argument("--sort", default="dday", choices=["dday", "views_low", "views_high", "name"])
    search.add_argument("--limit", type=int, default=20)
    search.set_defaults(func=cmd_search)

    detail_cmd = sub.add_parser("detail", help="상세 조회 (원문 파싱)")
    detail_cmd.add_argument("ident")
    detail_cmd.add_argument("--attachments", action="store_true", help="첨부(hwpx·pdf)에서 빈 항목 채우기")
    detail_cmd.set_defaults(func=cmd_detail)

    deadlines = sub.add_parser("deadlines", help="마감 일정 / ICS 생성")
    deadlines.add_argument("--days", type=int, default=30)
    deadlines.add_argument("--ics", help="ICS 저장 경로")
    deadlines.add_argument("--no-announce", action="store_true", help="발표일(추정) 제외")
    deadlines.set_defaults(func=cmd_deadlines)

    check = sub.add_parser("check", help="자격 판정 (프로필 대조)")
    check.add_argument("ident")
    check.set_defaults(func=cmd_check)

    dig = sub.add_parser("digest", help="아침 브리핑 (D-N, 경쟁 약한 순)")
    dig.add_argument("--days", type=int, default=7)
    dig.add_argument("--limit", type=int, default=10)
    dig.add_argument("--no-profile", action="store_true", help="프로필 무시(판정 없이)")
    dig.set_defaults(func=cmd_digest)

    chg = sub.add_parser("changes", help="최근 공고 변경(마감 연장·시상 변경)")
    chg.add_argument("--days", type=int, default=7)
    chg.set_defaults(func=cmd_changes)

    mark = sub.add_parser("mark", help="내 상태·제출 이력 기록")
    mark.add_argument("ident", nargs="?", help="공고 id (없는 공고면 --name 으로 등록)")
    mark.add_argument("state", choices=["submitted", "dropped", "skip"])
    mark.add_argument("--name", help="소스에 없는 공고를 직접 등록할 때의 이름")
    mark.add_argument("--host", help="--name 으로 등록할 때의 주최")
    mark.add_argument("--url", help="--name 으로 등록할 때의 원문 주소")
    mark.add_argument("--apply-end", dest="apply_end", help="--name 으로 등록할 때의 마감일 YYYY-MM-DD")
    mark.add_argument("--note")
    mark.add_argument("--submitted-at", dest="submitted_at", help="제출일 YYYY-MM-DD")
    mark.add_argument("--channel", choices=["email", "form", "site", "other"])
    mark.add_argument("--proof", choices=["yes", "no", "unknown"], help="상장·증빙 발급 여부")
    mark.add_argument("--proof-path", dest="proof_path")
    mark.add_argument("--result", choices=["pending", "announced", "won", "lost"])
    mark.add_argument("--result-note", dest="result_note")
    mark.set_defaults(func=cmd_mark)

    mine = sub.add_parser("my-list", help="내가 표시한 공고")
    mine.add_argument("--state", choices=["submitted", "dropped", "skip"])
    mine.add_argument("--missing-proof", action="store_true", help="증빙 미확인 제출건만")
    mine.set_defaults(func=cmd_my_list)

    idea = sub.add_parser("idea", help="내 아이디어 등록/목록 (재출품 감지용)")
    idea.add_argument("action", choices=["add", "list"])
    idea.add_argument("label", nargs="?", help="아이디어 이름 (add일 때)")
    idea.add_argument("--contest-id", dest="contest_id")
    idea.add_argument("--note")
    idea.set_defaults(func=cmd_idea)

    reusecmd = sub.add_parser("reuse", help="재출품 제한 조항·내 아이디어 유사도 확인")
    reusecmd.add_argument("ident")
    reusecmd.add_argument("--idea", help="지금 내려는 아이디어 이름")
    reusecmd.set_defaults(func=cmd_reuse)

    watchcmd = sub.add_parser("watch", help="범용 감시: 새 공모전·공고 일정·결과 발표 (1회 점검)")
    watchcmd.add_argument("--add-url", dest="add_url", help="임의 페이지 등록 (어느 주최든)")
    watchcmd.add_argument(
        "--add-board", dest="add_board", help="게시판(표) URL 등록 — 행 단위로 제목·날짜·링크"
    )
    watchcmd.add_argument("--add-contest", dest="add_contest", help="내 DB 공모전 id 등록 (쉼표 구분)")
    watchcmd.add_argument("--add-query", dest="add_query", help="검색어 등록 — 조건에 맞는 새 공고 알림")
    watchcmd.add_argument("--from-my-submissions", dest="from_my_submissions", action="store_true",
                          help="제출한 공모전(URL 있는 건)을 공모전 감시로 일괄 등록")
    watchcmd.add_argument("--match", help="url·board 감시의 알릴 정규식 (기본: 결과·수상·선정·시상)")
    watchcmd.add_argument(
        "--insecure", action="store_true",
        help="url·board 대상의 TLS 인증서 검증을 끈다(체인이 불완전한 사이트)",
    )
    watchcmd.add_argument("--label", help="사람이 알아볼 이름")
    watchcmd.add_argument("--list", action="store_true", help="등록된 감시 대상 보기")
    watchcmd.add_argument("--remove", help="삭제할 대상 id 또는 목록 번호")
    watchcmd.add_argument("--only", help="이번 점검에서 특정 대상만 (id 쉼표 구분)")
    watchcmd.add_argument("--baseline", action="store_true", help="지금 상태를 기준선으로 다시 저장(알림 없음)")
    watchcmd.add_argument("--quiet", action="store_true", help="새 소식이 없으면 아무것도 출력하지 않음(크론용)")
    watchcmd.add_argument("--refresh", action="store_true", help="점검 전에 소스 수집(refresh) 먼저")
    watchcmd.add_argument("--pages", type=int, default=3, help="--refresh 시 소스별 최대 페이지")
    watchcmd.set_defaults(func=cmd_watch)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "json", False) and args.command == "detail":
        pass
    try:
        return args.func(args)
    except (db.AmbiguousIdent, ics.UnsafePath) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
