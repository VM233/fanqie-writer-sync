"""Run the author's manuscript risk check and keep per-chapter results."""

from __future__ import annotations

import argparse
import html
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Callable

import fanqie_sync as sync


@dataclass(frozen=True)
class SourceChapter:
    chapter: sync.Chapter
    file: Path
    paragraphs: tuple[tuple[int, str], ...]


def read_sources(manuscript: Path) -> dict[int, SourceChapter]:
    merged = manuscript.is_file()
    if merged:
        paths = [manuscript]
    elif manuscript.is_dir():
        paths = sorted(p for p in manuscript.iterdir() if p.is_file() and p.suffix.lower() == ".txt")
    else:
        paths = []
    if not paths:
        raise sync.SyncError(f"没有可检测的正文 TXT：{manuscript}")

    sources = {}
    for path in paths:
        text = path.read_text(encoding="utf-8-sig")
        chapters = (sync.parse_chapters(text, str(path)) if merged
                    else sync.parse_chapter_directory([(path.name, text)], str(manuscript)))
        lines = text.splitlines()
        for number, chapter in chapters.items():
            if number in sources:
                raise sync.SyncError(f"正文中重复出现第{number}章。")
            paragraphs = tuple(
                (line_number, line) for line_number, line in
                enumerate(lines[chapter.start_line:chapter.end_line], start=chapter.start_line + 1)
                if line.strip()
            )
            sources[number] = SourceChapter(chapter, path, paragraphs)
    return sources


def scoped_numbers(selector: str, value: str, numbers: set[int]) -> set[int]:
    if selector == "all":
        return numbers.copy()
    if selector == "range":
        match = re.fullmatch(r"\s*([0-9]+)\s*[-–—－~～]\s*([0-9]+)\s*", value)
        if not match:
            raise sync.SyncError("请用 12-25 这样的格式输入范围。")
        start, end = map(int, match.groups())
        if start <= 0 or start > end:
            raise sync.SyncError("检测范围必须按正章号从小到大填写。")
        picked = {number for number in numbers if start <= number <= end}
        if not picked:
            raise sync.SyncError("所填范围中没有本地章节。")
        return picked

    parts = re.split(r"[\s,，、]+", value.strip())
    if not parts or any(not re.fullmatch(r"[0-9]+", part) for part in parts):
        raise sync.SyncError("请用 3,8,19 这样的格式输入具体章号。")
    picked = {int(part) for part in parts}
    missing = picked - numbers
    if missing:
        raise sync.SyncError(f"本地没有指定的章节：{sync.chapter_ranges(missing)}")
    return picked


def choose_targets(args: argparse.Namespace, numbers: set[int]) -> tuple[set[int], bool]:
    if args.all or args.chapter_range is not None or args.chapters is not None:
        if args.all:
            return numbers.copy(), args.recheck
        if args.chapter_range is not None:
            return scoped_numbers("range", args.chapter_range, numbers), args.recheck
        return scoped_numbers("chapters", args.chapters, numbers), args.recheck

    print(f"本地共有 {len(numbers)} 章。请选择检测目标。")
    print("1  全部\n2  指定范围\n3  指定章节\n0  退出")
    while True:
        choice = input("目标 [1/2/3/0]：").strip()
        if choice == "0":
            return set(), False
        try:
            if choice == "1":
                selected = numbers.copy()
            elif choice == "2":
                selected = scoped_numbers("range", input("章节范围，例如 12-25："), numbers)
            elif choice == "3":
                selected = scoped_numbers("chapters", input("章号，例如 3,8,19："), numbers)
            else:
                print("请输入 1、2、3 或 0。")
                continue
        except sync.SyncError as exc:
            print(exc)
            continue
        break
    if args.recheck:
        return selected, True
    while True:
        mode = input("回车只检未检、变更或失败章节，输入 R 复检全部所选章节：").strip().lower()
        if mode in {"", "r"}:
            return selected, mode == "r"
        print("请输入 R 或直接回车。")


def load_risk_state(path: Path, book_id: str) -> dict[str, Any]:
    empty = {"version": 2, "book_id": book_id, "chapters": {}, "failures": {}, "temporary_drafts": {}}
    state = sync.load_json(path, empty)
    if (not isinstance(state, dict) or state.get("version") not in (1, 2) or state.get("book_id") != book_id
            or not isinstance(state.get("chapters"), dict) or not isinstance(state.get("failures"), dict)
            or not all(isinstance(row, dict) and isinstance(row.get("risks"), list)
                       for row in state["chapters"].values())
            or not all(isinstance(row, dict) for row in state["failures"].values())):
        raise sync.SyncError(f"检测记录的版本、书号或格式不匹配：{path}")
    if state["version"] == 1:
        old_draft = state.pop("temporary_draft", None)
        if old_draft is not None and not isinstance(old_draft, dict):
            raise sync.SyncError(f"检测记录的旧临时稿格式不匹配：{path}")
        state["temporary_drafts"] = {"legacy": old_draft} if old_draft else {}
        state["version"] = 2
    drafts = state.get("temporary_drafts")
    if not isinstance(drafts, dict) or not all(isinstance(row, dict) and row for row in drafts.values()):
        raise sync.SyncError(f"检测记录的版本、书号或格式不匹配：{path}")
    return state


def needs_check(source: SourceChapter, state: dict[str, Any]) -> bool:
    key = str(source.chapter.number)
    digest = source.chapter.digest
    return (state["chapters"].get(key, {}).get("hash") != digest
            or state["failures"].get(key, {}).get("hash") == digest)


def compact(text: str) -> str:
    return "".join(text.split())


def snippet_matches(snippet: str, paragraphs: tuple[tuple[int, str], ...]) -> set[tuple[int, ...]]:
    """Match the exact passage across paragraph boundaries and keep repeated occurrences separate."""
    needle = compact(snippet)
    if not needle:
        return set()
    blocks = [compact(text) for _, text in paragraphs]
    offsets = []
    start = 0
    for block in blocks:
        offsets.append((start, start + len(block)))
        start += len(block)
    joined = "".join(blocks)
    candidates = set()
    start = joined.find(needle)
    while start != -1:
        end = start + len(needle)
        candidates.add(tuple(index for index, (left, right) in enumerate(offsets, 1)
                             if left < end and right > start))
        start = joined.find(needle, start + 1)
    return candidates


def localize_risks(source: SourceChapter, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    warnings = []
    for hit in hits:
        matches = snippet_matches(hit["snippet"], source.paragraphs)
        matched = sorted({index for occurrence in matches for index in occurrence})
        warnings.append({
            "risk": hit["risk"],
            "reasons": hit["reasons"],
            "snippet": hit["snippet"],
            "position": "verified" if len(matches) == 1 else ("candidates" if matched else "unlocated"),
            "paragraphs": [
                {"index": index, "line": source.paragraphs[index - 1][0], "text": source.paragraphs[index - 1][1]}
                for index in matched
            ],
        })
    return warnings


def check_record(source: SourceChapter, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": source.chapter.title,
        "hash": source.chapter.digest,
        "checked_at": sync.now_iso(),
        "file": str(source.file),
        "via": result["via"],
        "doc_version": result["doc_version"],
        "audit_order": result["audit_order"],
        "risk_count": result["risk_count"],
        "risks": localize_risks(source, result["hits"]),
    }


def save_report(path: Path, sources: dict[int, SourceChapter], state: dict[str, Any]) -> None:
    active = [(source, state["chapters"].get(str(number))) for number, source in sorted(sources.items())]
    current = [(source, record) for source, record in active if record and record["hash"] == source.chapter.digest]
    pending = [number for number, source in sources.items() if needs_check(source, state)]
    alerts = [(source, record) for source, record in current if record["risks"]]
    lines = [
        "# 番茄稿件风险提示",
        "",
        f"本地 {len(sources)} 章，{len(pending)} 章待检测或复检，{len(alerts)} 章有当前版本的风险记录。",
        "",
        "## 当前版本有风险的章节",
        "",
    ]
    for source, record in alerts:
        number = source.chapter.number
        lines.extend([
            f"### 第{number}章 {html.escape(source.chapter.title)}",
            "",
            f"- 文件 {html.escape(str(source.file))}",
            f"- 检测时间 {record['checked_at']}，番茄标记 {record['risk_count']} 项",
            "",
        ])
        for index, hit in enumerate(record["risks"], 1):
            lines.append(f"**{index}. {html.escape(hit['risk'])}**")
            if hit["snippet"]:
                lines.append(f"- 番茄提示片段 {html.escape(' '.join(hit['snippet'].splitlines()))}")
            if hit["position"] == "candidates":
                lines.append("- 下列行是按提示片段匹配的候选位置。")
            if not hit["paragraphs"]:
                lines.append("- 当前提示片段无法对应到本地正文行。")
            for paragraph in hit["paragraphs"]:
                line, text = source.paragraphs[paragraph["index"] - 1]
                lines.extend([f"- 原文第 {line} 行", f"  > {html.escape(text)}"])
            lines.append("")
    if not alerts:
        lines.extend(["当前版本没有已记录的风险项。", ""])
    if pending:
        lines.extend(["## 待检测或复检", "", sync.chapter_ranges(pending), ""])
        for number in pending:
            failure = state["failures"].get(str(number), {})
            if failure.get("hash") == sources[number].chapter.digest:
                lines.append(f"- 第{number}章 {html.escape(' '.join(failure['message'].splitlines()))}")
        lines.append("")
    if state["temporary_drafts"]:
        lines.extend(["## 待回收的临时草稿", ""])
        for record in state["temporary_drafts"].values():
            lines.append(f"- {html.escape(str(record.get('title', '身份记录不完整')))}")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_suffix(".tmp")
    staging.write_text("\n".join(lines), encoding="utf-8")
    staging.replace(path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="执行番茄编辑器的稿件风险提示并生成逐章报告。")
    parser.add_argument("--config", type=Path, help="逐书配置路径")
    parser.add_argument("--jobs", type=int, choices=sync.PARALLEL_PAGE_CHOICES, help="并行工作标签页数")
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--all", action="store_true", help="选择全部章节")
    targets.add_argument("--range", dest="chapter_range", help="选择章号范围，例如 12-25")
    targets.add_argument("--chapters", help="选择章号，例如 3,8,19")
    parser.add_argument("--recheck", action="store_true", help="复检全部所选章节，包括已有当前版本结果的章节")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--plan", action="store_true", help="只显示本次需要检测的章节")
    modes.add_argument("--report-only", action="store_true", help="按当前本地稿件刷新报告")
    return parser


def run_checks(config: dict[str, Any], planned: list[SourceChapter], state: dict[str, Any],
               checkpoint: Callable[[], None], *, pages: int | None = None) -> int:
    sync.require_playwright()
    from playwright.sync_api import Error as PlaywrightError
    from fanqie_risk_browser import ChapterScanError, RiskBrowser

    failed = 0
    pages = sync.parallel_page_count(config, pages)
    state_lock = Lock()
    drafts = state["temporary_drafts"]

    def remember_draft(key: str, slot: dict[str, Any]) -> None:
        with state_lock:
            record = slot.get("temporary_draft")
            if record:
                drafts[key] = record.copy()
            else:
                drafts.pop(key, None)
            checkpoint()

    try:
        with sync.browser_session(config, force_headed=True, parallel=pages > 1 and len(planned) > 1) as (_, page):
            sync.ensure_writer_login(page)

            def cleanup_remaining() -> None:
                errors = []
                for key, record in list(drafts.items()):
                    slot = {"temporary_draft": record.copy()}
                    cleanup = RiskBrowser(page, config, slot, lambda: remember_draft(key, slot))
                    try:
                        cleanup.cleanup_pending()
                    except (sync.SyncError, PlaywrightError) as exc:
                        errors.append(f"{record.get('title', key)}：{exc}")
                if errors:
                    raise sync.SyncError("仍有临时稿待回收。\n" + "\n".join(errors))

            cleanup_remaining()
            if not planned:
                return 0
            control = RiskBrowser(page, config, {}, checkpoint)
            control.load_catalogs()
            catalog = control.catalog
            expect_present = pages > 1 and len(planned) > 1 and bool(config.get("_worker_endpoint"))

            def check_one(editor: Any, worker_config: dict[str, Any], source: SourceChapter) -> None:
                nonlocal failed
                chapter = source.chapter
                key = str(chapter.number)
                slot: dict[str, Any] = {}
                browser = RiskBrowser(editor, worker_config, slot, lambda: remember_draft(key, slot), catalog)
                status = {"hash": chapter.digest, "message": "上次检测尚未完成。", "at": sync.now_iso()}
                with state_lock:
                    state["failures"][key] = status
                    checkpoint()
                print(f"检测第{key}章 {chapter.title}", flush=True)
                try:
                    result = browser.check(chapter)
                except Exception as exc:
                    why = str(exc).splitlines()
                    with state_lock:
                        failed += 1
                        state["failures"][key] = {**status, "message": why[0] if why else type(exc).__name__}
                        checkpoint()
                    if not isinstance(exc, ChapterScanError):
                        raise
                    print(f"第{key}章待复检：{exc}", flush=True)
                else:
                    record = check_record(source, result)
                    with state_lock:
                        state["chapters"][key] = record
                        state["failures"].pop(key)
                        checkpoint()
                    print(f"第{key}章完成，番茄标记 {result['risk_count']} 项。", flush=True)
                browser.cleanup_pending(expect_present=expect_present)

            try:
                sync.run_page_jobs(page, config, planned, pages, check_one)
            finally:
                # The batch has joined its workers. A serial read can confirm which drafts remain.
                cleanup_remaining()
    except PlaywrightError as exc:
        detail = exc.message.splitlines()
        raise sync.SyncError(f"番茄窗口操作未完成。{detail[0] if detail else ''}") from exc
    return failed


def execute(args: argparse.Namespace, config: dict[str, Any]) -> int:
    book_id = config["book_id"]
    if not book_id:
        raise sync.SyncError("请先在本书番茄配置中填写书号。")
    data_dir = config["state_file"].parent / "risk-check" / book_id
    state_path, report_path = data_dir / "state.json", data_dir / "report.md"
    sources = read_sources(config["manuscript"])
    selected, recheck = (set(), False) if args.report_only else choose_targets(args, set(sources))
    if not selected and not args.report_only:
        return 0

    if args.plan:
        state = load_risk_state(state_path, book_id)
        planned = [number for number in sorted(selected) if recheck or needs_check(sources[number], state)]
        print(f"选中 {len(selected)} 章，待检测 {len(planned)} 章。")
        if planned:
            print(f"检测范围：{sync.chapter_ranges(planned)}")
        if state["temporary_drafts"]:
            print(f"还有 {len(state['temporary_drafts'])} 条已登记的临时草稿需要回收。")
        return 0

    with sync.exclusive_lock(config["state_file"].parent / "sync.lock"):
        state = load_risk_state(state_path, book_id)
        if args.report_only:
            save_report(report_path, sources, state)
            print(f"风险报告：{report_path}")
            return 0
        planned = [sources[number] for number in sorted(selected) if recheck or needs_check(sources[number], state)]
        print(f"选中 {len(selected)} 章，待检测 {len(planned)} 章。", flush=True)
        failed = 0
        report_failed = False

        def checkpoint() -> None:
            sync.save_json(state_path, state)

        try:
            if planned or state["temporary_drafts"]:
                failed = run_checks(config, planned, state, checkpoint, pages=getattr(args, "jobs", None))
        finally:
            try:
                current = read_sources(config["manuscript"])
                save_report(report_path, current, state)
                print(f"风险报告：{report_path}", flush=True)
            except (OSError, sync.SyncError) as exc:
                report_failed = True
                print(f"报告刷新失败：{exc}。逐章检测记录保存在 {state_path}", file=sys.stderr)
        return int(bool(failed or report_failed))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = sync.load_config(args.config or sync.find_config())
        return execute(args, config)
    except KeyboardInterrupt:
        print("检测已中断。下次运行会继续检查待检测章节和已登记的临时稿。", file=sys.stderr)
        return 130
    except EOFError:
        print("未选择检测目标。也可以用 --all、--range 或 --chapters 指定目标。", file=sys.stderr)
        return 2
    except (sync.SyncError, OSError, ValueError) as exc:
        print(f"检测未完成：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
