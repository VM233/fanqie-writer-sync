#!/usr/bin/env python3
"""将本地章节变更安全同步到番茄作家后台。

plan/baseline 只使用标准库；联网命令在运行时才需要 Playwright。
支持整本 TXT 和分章目录。默认以本书已记录的同步版本为准。
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Iterable


CONFIG_NAME = "fanqie_sync_config.json"
WRITER_ORIGIN = "https://fanqienovel.com"
WRITER_BOOKS_URL = f"{WRITER_ORIGIN}/main/writer/book-manage"
WRITER_USER_INFO_URL = f"{WRITER_ORIGIN}/api/user/info/v2"
VOLUME_LIST_PATH = "/api/author/volume/volume_list/v1"
CHAPTER_LIST_PATH = "/api/author/chapter/chapter_list/v1"
DRAFT_LIST_PATH = "/api/author/chapter/draft_list/v1"
DRAFT_SAVE_PATH = "/api/author/article/cover_article/v0"
CATALOG_TIMEOUT_MS = 25_000
PLAN_VERSION = 1
STATE_VERSION = 1
DRAFT_VERIFY_RETRY_DELAYS_MS = (0, 700, 1400, 2400)
CHAPTER_HEADING_RE = re.compile(
    r"^\s*=*\s*第\s*(?P<number>\d+)\s*章\s*(?P<title>.*?)\s*=*\s*$"
)
STATUS_RE = re.compile(r"审核中|修改审核中|待审核|已发布|定时发布|已提交")
INTERMEDIATE_PUBLISH_DIALOG_RE = re.compile(
    r"错别字|智能纠错|风险检测|发布提示|继续发布|"
    r"非章节内容|作者有话说|是否确定提交"
)


class SyncError(RuntimeError):
    pass


class ChapterNotFound(SyncError):
    pass


class RemoteChapterMissing(SyncError):
    pass


class VolumeMismatch(SyncError):
    pass


@dataclasses.dataclass(frozen=True)
class Chapter:
    number: int
    title: str
    body: str
    start_line: int
    end_line: int
    digest: str

    def as_dict(self, include_body: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "number": self.number,
            "title": self.title,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "hash": self.digest,
            "characters": len(self.body),
        }
        if include_body:
            data["body"] = self.body
        return data


@dataclasses.dataclass(frozen=True)
class Change:
    kind: str
    number: int
    chapter: Chapter | None
    previous: Chapter | None
    compared_against: str

    def as_dict(self) -> dict[str, Any]:
        source = self.chapter or self.previous
        return {
            "kind": self.kind,
            "number": self.number,
            "title": source.title if source else "",
            "hash": self.chapter.digest if self.chapter else None,
            "previous_hash": self.previous.digest if self.previous else None,
            "characters": len(self.chapter.body) if self.chapter else 0,
            "compared_against": self.compared_against,
        }


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def platform_body(text: str) -> str:
    """番茄正文不保留空段落；本地稿件仍可继续使用段间空行。"""
    normalized = normalize_text(text)
    return "\n".join(line for line in normalized.split("\n") if line.strip())


def chapter_digest(title: str, body: str) -> str:
    payload = f"{title.strip()}\0{platform_body(body)}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def parse_chapters(text: str, source: str = "<text>") -> dict[int, Chapter]:
    lines = text.lstrip("\ufeff").splitlines()
    headings: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        match = CHAPTER_HEADING_RE.match(line)
        if not match:
            continue
        number = int(match.group("number"))
        title = match.group("title").strip().strip("=").strip()
        if not title:
            raise SyncError(f"{source}:{index + 1} 的第{number}章缺少标题。")
        headings.append((index, number, title))

    if not headings:
        raise SyncError(f"{source} 未识别到章节标题。")

    chapters: dict[int, Chapter] = {}
    for pos, (heading_index, number, title) in enumerate(headings):
        if number in chapters:
            raise SyncError(f"{source} 出现重复章节号：第{number}章。")
        body_end = headings[pos + 1][0] if pos + 1 < len(headings) else len(lines)
        body = normalize_text("\n".join(lines[heading_index + 1 : body_end]))
        if not body:
            raise SyncError(f"{source}:{heading_index + 1} 的第{number}章正文为空。")
        chapters[number] = Chapter(
            number=number,
            title=title,
            body=body,
            start_line=heading_index + 1,
            end_line=body_end,
            digest=chapter_digest(title, body),
        )
    return chapters


def run_git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check and result.returncode != 0:
        raise SyncError(result.stderr.strip() or f"git {' '.join(args)} 执行失败。")
    return result


def git_root(start: Path) -> Path:
    result = run_git(["rev-parse", "--show-toplevel"], start)
    return Path(result.stdout.strip()).resolve()


def git_commit(root: Path) -> str:
    return run_git(["rev-parse", "--verify", "HEAD"], root, check=False).stdout.strip()


def git_file_at_ref(root: Path, file_path: Path, ref: str) -> str | None:
    try:
        relative = file_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise SyncError(f"正文文件必须位于 Git 仓库内：{file_path}") from exc
    result = run_git(["show", f"{ref}:{relative}"], root, check=False)
    if result.returncode != 0:
        return None
    return result.stdout


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"无法读取 JSON：{path}：{exc}") from exc


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    # A Windows reader can briefly block replacement after the write succeeds.
    retry_intervals = (0.05, 0.10, 0.20, 0.40, 0.80)
    for attempt in range(len(retry_intervals) + 1):
        try:
            temporary.replace(path)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or attempt == len(retry_intervals):
                raise
            time.sleep(retry_intervals[attempt])


def find_config() -> Path:
    cwd = Path.cwd()
    for directory in (cwd, *cwd.parents):
        candidate = directory / CONFIG_NAME
        if candidate.is_file():
            return candidate
    return Path(__file__).with_name(CONFIG_NAME)


def load_config(config_path: Path) -> dict[str, Any]:
    config_path = config_path.resolve()
    config = load_json(config_path, None)
    if not isinstance(config, dict):
        raise SyncError(f"配置文件不存在或格式错误：{config_path}")
    local_path = config_path.with_name(f"{config_path.stem}.local{config_path.suffix}")
    local = load_json(local_path, {})
    if not isinstance(local, dict):
        raise SyncError(f"本地配置必须是 JSON 对象：{local_path}")
    browser = config.get("browser", {})
    local_browser = local.get("browser", {})
    if not isinstance(browser, dict) or not isinstance(local_browser, dict):
        raise SyncError("browser 必须是 JSON 对象。")
    config.update(local)
    browser = {**browser, **local_browser}
    config["browser"] = browser
    for key in ("book_name", "manuscript"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise SyncError(f"配置缺少 {key}。")
    book_id = str(config.get("book_id") or "").strip()
    if book_id and not re.fullmatch(r"[0-9]+", book_id):
        raise SyncError("book_id 必须是番茄作品设置中的数字书号。")
    config["book_id"] = book_id
    base = config_path.parent
    config["_config_path"] = config_path
    config["_base"] = base
    config["manuscript"] = (base / config["manuscript"]).resolve()
    config["state_file"] = (base / config.get("state_file", ".fanqie-sync/state.json")).resolve()
    config["artifact_dir"] = (
        base / config.get("artifact_dir", ".fanqie-sync/artifacts")
    ).resolve()
    browser.setdefault("mode", "persistent")
    browser.setdefault("channel", "msedge" if os.name == "nt" else None)
    browser.setdefault("headless", False)
    browser.setdefault("cdp_url", "http://127.0.0.1:9222")
    browser["profile_dir"] = (
        base / browser.get("profile_dir", ".fanqie-sync/browser-profile")
    ).resolve()
    config.setdefault("baseline_ref", None)
    if config["baseline_ref"] is not None and (
        not isinstance(config["baseline_ref"], str) or not config["baseline_ref"].strip()
    ):
        raise SyncError("baseline_ref 必须是 Git 引用或 null。")
    config.setdefault("max_apply_chapters", 10)
    config.setdefault("max_manage_pages", 30)
    for key in ("max_apply_chapters", "max_manage_pages"):
        if type(config[key]) is not int or config[key] < 1:
            raise SyncError(f"{key} 必须是正整数。")
    config.setdefault("ai_declaration", None)
    config.setdefault("create_missing_chapters", False)
    config.setdefault("missing_chapters_to_draft", True)
    for key in ("create_missing_chapters", "missing_chapters_to_draft"):
        if type(config[key]) is not bool:
            raise SyncError(f"{key} 必须是布尔值。")
    if type(browser["headless"]) is not bool:
        raise SyncError("browser.headless 必须是布尔值。")
    rules = config.setdefault("volume_rules", [])
    if not isinstance(rules, list):
        raise SyncError("volume_rules 必须是数组。")
    normalized_rules: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict) or not rule.get("start_chapter") or not rule.get("volume"):
            raise SyncError("volume_rules 每项必须包含 start_chapter 和 volume。")
        start = int(rule["start_chapter"])
        if start <= 0:
            raise SyncError("volume_rules.start_chapter 必须大于 0。")
        normalized_rules.append({"start_chapter": start, "volume": str(rule["volume"]).strip()})
    starts = [rule["start_chapter"] for rule in normalized_rules]
    if len(starts) != len(set(starts)):
        raise SyncError("volume_rules 不能出现重复的 start_chapter。")
    config["volume_rules"] = sorted(normalized_rules, key=lambda item: item["start_chapter"])
    return config


def volume_for_chapter(config: dict[str, Any], number: int) -> str | None:
    selected: str | None = None
    for rule in config.get("volume_rules", []):
        if number < int(rule["start_chapter"]):
            break
        selected = str(rule["volume"])
    return selected


def load_state(config: dict[str, Any]) -> dict[str, Any]:
    state = load_json(
        config["state_file"],
        {"version": STATE_VERSION, "book_id": str(config["book_id"]), "chapters": {}},
    )
    if not isinstance(state, dict) or not isinstance(state.get("chapters"), dict):
        raise SyncError("同步状态格式错误。")
    if str(state.get("book_id")) != str(config["book_id"]):
        raise SyncError("同步状态中的 book_id 与配置不一致，拒绝继续。")
    state.setdefault("version", STATE_VERSION)
    state.setdefault("chapters", {})
    state.setdefault("ignored_deleted_chapters", {})
    return state


def parse_chapter_directory(
    files: Iterable[tuple[str, str]], source: str
) -> dict[int, Chapter]:
    chapters: dict[int, Chapter] = {}
    names: dict[int, str] = {}
    for filename, text in files:
        path = f"{source}/{filename}"
        lines = text.lstrip("\ufeff").splitlines()
        first = next((index for index, line in enumerate(lines) if line.strip()), None)
        match = CHAPTER_HEADING_RE.fullmatch(lines[first]) if first is not None else None
        if match is None:
            raise SyncError(f"{path} 的首个非空行缺少章号和标题。")
        number = int(match.group("number"))
        title = match.group("title").strip().strip("=").strip()
        body = normalize_text("\n".join(lines[first + 1:]))
        named = re.match(r"^第\s*(\d+)\s*章", filename)
        if named and int(named.group(1)) != number:
            raise SyncError(f"{path} 的文件名与章首章号不符。")
        if not title or not body:
            raise SyncError(f"{path} 的第{number}章缺少标题或正文。")
        if number in chapters:
            raise SyncError(f"{source} 重复第{number}章：{names[number]}、{filename}。")
        chapters[number] = Chapter(
            number, title, body, first + 1, len(lines), chapter_digest(title, body)
        )
        names[number] = filename
    return chapters


def read_manuscript(manuscript: Path) -> dict[int, Chapter]:
    if manuscript.is_file():
        return parse_chapters(manuscript.read_text(encoding="utf-8-sig"), str(manuscript))
    if not manuscript.is_dir():
        raise SyncError(f"正文 TXT 或章节目录不存在：{manuscript}")
    files = sorted(path for path in manuscript.iterdir() if path.is_file() and path.suffix.lower() == ".txt")
    if not files:
        raise SyncError(f"章节目录中没有 TXT：{manuscript}")
    texts = ((path.name, path.read_text(encoding="utf-8-sig")) for path in files)
    return parse_chapter_directory(texts, str(manuscript))


def git_chapters_at_ref(root: Path, manuscript: Path, ref: str) -> dict[int, Chapter]:
    commit = run_git(
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], root
    ).stdout.strip()
    if manuscript.is_file():
        text = git_file_at_ref(root, manuscript, commit)
        return parse_chapters(text, f"{ref}:{manuscript.name}") if text is not None else {}

    relative = manuscript.relative_to(root).as_posix()
    tree = commit if relative == "." else f"{commit}:{relative}"
    listing = run_git(["ls-tree", "-z", tree], root, check=False)
    if listing.returncode:
        return {}
    entries: list[tuple[str, str]] = []
    for entry in filter(None, listing.stdout.split("\0")):
        metadata, filename = entry.split("\t", 1)
        mode, kind, oid = metadata.split()
        if kind == "blob" and mode.startswith("100") and filename.lower().endswith(".txt"):
            entries.append((oid, filename))
    if not entries:
        return {}
    result = subprocess.run(
        ["git", "cat-file", "--batch"],
        input="".join(f"{oid}\n" for oid, _ in entries).encode("ascii"),
        cwd=root, capture_output=True,
    )
    if result.returncode:
        raise SyncError("无法批量读取 Git 基线中的章节。")

    def texts():
        cursor = 0
        for oid, filename in entries:
            end = result.stdout.index(b"\n", cursor)
            header = result.stdout[cursor:end].split()
            if len(header) != 3 or header[:2] != [oid.encode("ascii"), b"blob"]:
                raise SyncError(f"Git 基线无法读取章节：{filename}")
            start = end + 1
            cursor = start + int(header[2])
            if result.stdout[cursor:cursor + 1] != b"\n":
                raise SyncError(f"Git 基线中的章节长度不符：{filename}")
            yield filename, result.stdout[start:cursor].decode("utf-8-sig")
            cursor += 1

    return parse_chapter_directory(texts(), f"{ref}:{relative}")


def current_and_baseline(config: dict[str, Any]) -> tuple[Path, dict[int, Chapter], dict[int, Chapter]]:
    manuscript: Path = config["manuscript"]
    current = read_manuscript(manuscript)
    root = git_root(manuscript if manuscript.is_dir() else manuscript.parent)
    ref = config.get("baseline_ref")
    baseline = git_chapters_at_ref(root, manuscript, ref) if ref else {}
    return root, current, baseline


def calculate_changes(
    config: dict[str, Any], include_all: bool = False
) -> tuple[Path, dict[int, Chapter], list[Change]]:
    state = load_state(config)
    original_ref = config.get("baseline_ref")
    effective_ref = (state.get("last_successful_git_commit") or original_ref) if original_ref else None
    config["baseline_ref"] = effective_ref
    try:
        root, current, baseline = current_and_baseline(config)
    finally:
        config["baseline_ref"] = original_ref
    synced = state["chapters"]
    ignored_deleted = state.get("ignored_deleted_chapters", {})
    changes: list[Change] = []

    state_numbers = {int(number) for number in synced if str(number).isdigit()}
    for number in sorted(set(current) | set(baseline) | state_numbers):
        chapter = current.get(number)
        previous = baseline.get(number)
        state_entry = synced.get(str(number))
        ignored_entry = ignored_deleted.get(str(number))
        compared_against = f"git:{effective_ref}" if effective_ref else "no-baseline"

        if chapter is None:
            if ignored_entry:
                continue
            if previous is None and state_entry:
                previous = Chapter(
                    number=number,
                    title=state_entry.get("title") or "未知标题",
                    body="",
                    start_line=0,
                    end_line=0,
                    digest=state_entry.get("hash") or "",
                )
                compared_against = "last-successful-sync"
            changes.append(Change("deleted", number, None, previous, compared_against))
            continue
        if ignored_entry:
            changes.append(
                Change("added", number, chapter, previous, "accepted-local-deletion")
            )
            continue
        if include_all:
            changes.append(Change("all", number, chapter, previous, "--all"))
            continue
        if state_entry and state_entry.get("hash"):
            compared_against = "last-successful-sync"
            if chapter.digest != state_entry["hash"]:
                changes.append(Change("modified", number, chapter, previous, compared_against))
            continue
        if previous is None:
            changes.append(Change("added", number, chapter, None, compared_against))
        elif chapter.digest != previous.digest:
            changes.append(Change("modified", number, chapter, previous, compared_against))

    return root, current, changes


def parse_chapter_selection(value: str | None) -> set[int] | None:
    if not value:
        return None
    selected: set[int] = set()
    for part in value.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            left, right = token.split("-", 1)
            start, end = int(left), int(right)
            if start > end:
                raise SyncError(f"章节范围倒置：{token}")
            selected.update(range(start, end + 1))
        else:
            selected.add(int(token))
    return selected


def filter_changes(changes: Iterable[Change], selection: set[int] | None) -> list[Change]:
    result = list(changes)
    if selection is not None:
        result = [change for change in result if change.number in selection]
    return result


def chapter_ranges(numbers: Iterable[int]) -> str:
    ordered = iter(sorted(set(numbers)))
    start = next(ordered, None)
    if start is None:
        return ""
    end = start
    ranges = []
    for number in ordered:
        if number != end + 1:
            ranges.append((start, end))
            start = number
        end = number
    ranges.append((start, end))
    return "、".join(str(first) if first == last else f"{first}–{last}" for first, last in ranges)


def is_unrecorded(change: Change) -> bool:
    return change.kind == "added" and change.compared_against == "no-baseline"


def print_plan(changes: list[Change]) -> None:
    if not changes:
        print("没有检测到需要同步的章节。")
        return
    labels = {"modified": "修改", "added": "新增", "deleted": "删除(阻止)", "all": "全部"}
    print(f"本地计划有 {len(changes)} 项：")
    print("状态       章节       字符数   标题")
    print("-" * 72)
    for change in changes:
        chapter = change.chapter or change.previous
        chars = len(change.chapter.body) if change.chapter else 0
        title = chapter.title if chapter else "未知标题"
        label = labels[change.kind]
        if is_unrecorded(change):
            label = "无同步记录"
        print(f"{label:<10} 第{change.number:<4}章 {chars:>7}   {title}")


def write_plan(config: dict[str, Any], root: Path, changes: list[Change]) -> Path:
    plan_path = config["state_file"].parent / "last-plan.json"
    save_json(
        plan_path,
        {
            "version": PLAN_VERSION,
            "created_at": now_iso(),
            "git_commit": git_commit(root),
            "book_id": str(config["book_id"]),
            "book_name": config["book_name"],
            "changes": [change.as_dict() for change in changes],
        },
    )
    return plan_path


def require_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SyncError(
            "缺少 Playwright。请在工具目录运行："
            "python -m pip install -r requirements-fanqie-sync.txt"
        ) from exc
    return sync_playwright


@contextlib.contextmanager
def exclusive_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            def acquire():
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(lock, fcntl.LOCK_UN)

        try:
            acquire()
        except OSError as exc:
            raise SyncError(f"同步目录或浏览器配置正被占用：{lock_path}") from exc
        try:
            yield
        finally:
            release()


@contextlib.contextmanager
def browser_session(config: dict[str, Any], force_headed: bool = False):
    browser_cfg = config["browser"]
    profile_lock = (
        exclusive_lock(browser_cfg["profile_dir"] / "fanqie-sync.lock")
        if browser_cfg["mode"] == "persistent" else contextlib.nullcontext()
    )
    with profile_lock:
        sync_playwright = require_playwright()
        playwright = sync_playwright().start()
        context = None
        owned_context = False
        owned_pages: list[Any] = []

        def track_page(page):
            owned_pages.append(page)
            page.on("popup", track_page)

        try:
            if browser_cfg["mode"] == "cdp":
                browser = playwright.chromium.connect_over_cdp(browser_cfg["cdp_url"])
                if not browser.contexts:
                    raise SyncError("CDP 浏览器没有可用 context。")
                context = browser.contexts[0]
                track_page(context.new_page())
            elif browser_cfg["mode"] == "persistent":
                browser_cfg["profile_dir"].mkdir(parents=True, exist_ok=True)
                try:
                    context = playwright.chromium.launch_persistent_context(
                        user_data_dir=str(browser_cfg["profile_dir"]),
                        channel=browser_cfg.get("channel") or None,
                        headless=(
                            False
                            if force_headed
                            else bool(browser_cfg.get("headless", False))
                        ),
                        viewport={"width": 1440, "height": 1000},
                        accept_downloads=False,
                    )
                except Exception as exc:
                    raise SyncError(
                        "专用浏览器启动失败；请核对 browser.channel 对应的浏览器及配置目录占用。"
                    ) from exc
                owned_context = True
            else:
                raise SyncError(f"未知浏览器模式：{browser_cfg['mode']}")
            page = owned_pages[0] if owned_pages else (context.pages[0] if context.pages else context.new_page())
            yield context, page
        finally:
            for owned_page in reversed(owned_pages):
                with contextlib.suppress(Exception):
                    owned_page.close()
            if owned_context and context is not None:
                context.close()
            # CDP 模式绝不能 browser.close()，否则会关闭用户现有浏览器。
            playwright.stop()


def manage_url(config: dict[str, Any], page_type: str = "1") -> str:
    name = urllib.parse.quote(str(config["book_name"]), safe="")
    return (
        f"{WRITER_ORIGIN}/main/writer/chapter-manage/"
        f"{config['book_id']}&{name}?type={page_type}"
    )


def is_writer_route(address: str) -> bool:
    url = urllib.parse.urlsplit(address)
    if (url.scheme, url.hostname) != ("https", "fanqienovel.com"):
        return False
    path = url.path.lower()
    return path.startswith("/main/writer/") and not any(
        word in path.split("/") for word in ("login", "passport", "auth")
    )


def is_logged_in(page: Any) -> bool:
    return is_writer_route(page.url)


def wait_for_page(page: Any, milliseconds: int = 2500) -> None:
    with contextlib.suppress(Exception):
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    page.wait_for_timeout(milliseconds)


def goto_page(page: Any, url: str, retries: int = 2) -> None:
    """容忍番茄登录完成/SPA 初始化时抢先触发的重定向。"""
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            page.goto(url, wait_until="commit", timeout=25_000)
            wait_for_page(page)
            return
        except Exception as exc:
            last_error = exc
            message = str(exc)
            if "interrupted by another navigation" not in message:
                raise SyncError(f"页面导航失败：{message}") from exc
            wait_for_page(page, 1200)
            if attempt < retries:
                continue
    raise SyncError(f"页面连续发生导航竞态：{last_error}")


def visible_locator(locator: Any) -> Any | None:
    for index in range(locator.count()):
        item = locator.nth(index)
        with contextlib.suppress(Exception):
            if item.is_visible():
                return item
    return None


def dismiss_guides(page: Any) -> None:
    # 不点击“下一步”，避免误入提交链路；只清理明确的教程按钮。
    dialogs = page.locator(
        '[role="dialog"], .arco-modal, .byte-modal, .reactour__helper, [class*="reactour"]'
    )
    for _ in range(6):
        clicked = False
        for index in range(dialogs.count()):
            dialog = dialogs.nth(index)
            with contextlib.suppress(Exception):
                if not dialog.is_visible():
                    continue
                text = dialog.inner_text()
                classes = dialog.get_attribute("class") or ""
                is_tutorial = "reactour" in classes.lower() or bool(
                    re.search(r"引导|教程|欢迎|这里可以设置分卷", text)
                )
                if not is_tutorial and not re.search(r"知道了|跳过|完成", text):
                    continue
                labels = ["我知道了", "知道了", "跳过", "完成"]
                if is_tutorial:
                    labels.append("下一步")
                for label in labels:
                    button = visible_locator(dialog.get_by_text(label, exact=True))
                    if button:
                        button.click()
                        page.wait_for_timeout(400)
                        clicked = True
                        break
            if clicked:
                break
        if not clicked:
            return


def continue_latest_draft(page: Any) -> bool:
    dialogs = page.locator('[role="dialog"], .arco-modal, .byte-modal')
    for index in range(dialogs.count()):
        dialog = dialogs.nth(index)
        try:
            if not dialog.is_visible():
                continue
            text = dialog.inner_text()
            if not re.search(r"有刚刚更新的(?:草稿|章节)", text):
                continue
            button = visible_locator(dialog.get_by_text("继续编辑", exact=True))
            if button is None:
                raise SyncError("检测到草稿恢复弹窗，但未找到“继续编辑”。")
            button.click()
            page.wait_for_timeout(1000)
            return True
        except SyncError:
            raise
        except Exception:
            continue
    return False


def chapter_row_on_current_page(page: Any, number: int) -> tuple[Any, str] | None:
    entries = indexed_chapter_rows_on_current_page(page)
    if entries:
        return next(((row, text) for chapter, row, text in entries if chapter == number), None)
    pattern = re.compile(rf"第\s*{number}\s*章(?:\D|$)")
    rows = page.locator("tr, li, .chapter-item, [class*='chapter-item']")
    candidates: list[tuple[int, int, str]] = []
    for index in range(rows.count()):
        row = rows.nth(index)
        try:
            if not row.is_visible():
                continue
            text = re.sub(r"\s+", " ", row.inner_text()).strip()
            if pattern.search(text):
                candidates.append((len(text), index, text))
        except Exception:
            continue
    if not candidates:
        return None
    _, index, text = min(candidates)
    return rows.nth(index), text


def indexed_chapter_rows_on_current_page(page: Any) -> list[tuple[int, Any, str]]:
    rows = page.locator("tr")
    pattern = re.compile(r"第\s*(\d+)\s*章")
    result: list[tuple[int, Any, str]] = []
    visible = rows.evaluate_all(
        """nodes => {
            const rows = [];
            for (const [index, node] of nodes.entries()) {
                if (node.getClientRects().length && getComputedStyle(node).visibility === 'visible')
                    rows.push([index, node.innerText]);
            }
            return rows;
        }"""
    )
    for index, content in visible:
        text = re.sub(r"\s+", " ", content).strip()
        match = pattern.search(text)
        if match:
            result.append((int(match.group(1)), rows.nth(index), text))
    return result


def page_index_key(volume: str | None) -> str:
    return volume or "__default__"


def published_lookup_cache_enabled(config: dict[str, Any]) -> bool:
    return bool(config.get("_published_lookup_cache_enabled", True))


def remember_chapter_pages(
    config: dict[str, Any], volume: str | None, page_number: int, numbers: Iterable[int]
) -> None:
    if not published_lookup_cache_enabled(config):
        return
    index = config.setdefault("_published_page_index", {})
    volume_index = index.setdefault(page_index_key(volume), {})
    locations = config.setdefault("_published_chapter_locations", {})
    for number in numbers:
        volume_index[str(number)] = page_number
        locations[str(number)] = {"volume": volume, "page": page_number}


def cached_chapter_page(
    config: dict[str, Any], volume: str | None, number: int
) -> int | None:
    value = (
        config.get("_published_page_index", {})
        .get(page_index_key(volume), {})
        .get(str(number))
    )
    return int(value) if value is not None else None


def cached_chapter_location(
    config: dict[str, Any], number: int
) -> tuple[str | None, int] | None:
    value = config.get("_published_chapter_locations", {}).get(str(number))
    if not value:
        return None
    return value.get("volume"), int(value["page"])


def forget_cached_chapter_page(
    config: dict[str, Any], volume: str | None, number: int
) -> None:
    volume_index = config.get("_published_page_index", {}).get(
        page_index_key(volume), {}
    )
    volume_index.pop(str(number), None)
    location = config.get("_published_chapter_locations", {}).get(str(number))
    if location and location.get("volume") == volume:
        config["_published_chapter_locations"].pop(str(number), None)


def chapter_number_from_catalog(row: dict[str, Any], label: str | None = None) -> int | None:
    index = row.get("index")
    title = row.get("title")
    heading = CHAPTER_HEADING_RE.fullmatch(title.strip()) if isinstance(title, str) else None
    declared = int(heading["number"]) if heading else None
    if label and type(index) is int and index > 0 and declared is not None and index != declared:
        raise SyncError(f"番茄{label}第{declared}章的标题章号和后台章号不一致。")
    number = declared if declared is not None else index
    return number if type(number) is int and number > 0 else None


def remember_draft_pages(config: dict[str, Any], page_number: int, rows: Iterable[dict[str, Any]]) -> None:
    chapter_pages = config.setdefault("_draft_chapter_pages", {})
    item_pages = config.setdefault("_draft_item_pages", {})
    for row in rows:
        number = chapter_number_from_catalog(row)
        if number is not None:
            chapter_pages[number] = page_number
        item_id = str(row.get("item_id", ""))
        if re.fullmatch(r"[0-9]+", item_id):
            item_pages[item_id] = page_number


def cached_draft_item_page(config: dict[str, Any], item_id: str) -> int | None:
    return config.get("_draft_item_pages", {}).get(item_id)


def index_and_find_on_current_page(
    page: Any,
    config: dict[str, Any],
    volume: str | None,
    page_number: int,
    target_number: int,
) -> tuple[Any, str] | None:
    entries = indexed_chapter_rows_on_current_page(page)
    remember_chapter_pages(
        config, volume, page_number, (number for number, _, _ in entries)
    )
    for number, row, text in entries:
        if number == target_number:
            return row, text
    # 兼容未来不再使用 table/tr 的页面结构；正常表格页不会重复读取。
    if not entries:
        return chapter_row_on_current_page(page, target_number)
    return None


def manage_volume_select(page: Any) -> Any | None:
    selectors = page.locator(".serial-select:not(.chapter-status-select)")
    return visible_locator(selectors)


def current_manage_volume(page: Any) -> str | None:
    selector = manage_volume_select(page)
    if selector is None:
        return None
    return re.sub(r"\s+", " ", selector.inner_text()).strip()


def list_manage_volumes(page: Any) -> list[str]:
    selector = manage_volume_select(page)
    if selector is None:
        return []
    current = current_manage_volume(page)
    selector.click()
    page.wait_for_timeout(250)
    options = page.locator("li.byte-select-option.chapter-select-option")
    result: list[str] = []
    for index in range(options.count()):
        option = options.nth(index)
        with contextlib.suppress(Exception):
            if option.is_visible():
                name = re.sub(r"\s+", " ", option.inner_text()).strip()
                if name and name not in result:
                    result.append(name)
    page.keyboard.press("Escape")
    if current and current not in result:
        result.append(current)
    return result


def select_manage_volume(page: Any, volume: str) -> None:
    current = current_manage_volume(page)
    if current == volume:
        return
    selector = manage_volume_select(page)
    if selector is None:
        raise SyncError(f"章节管理页没有分卷选择器，无法切换到“{volume}”。")
    selector.click()
    page.wait_for_timeout(250)
    options = page.locator("li.byte-select-option.chapter-select-option")
    target = None
    available: list[str] = []
    for index in range(options.count()):
        option = options.nth(index)
        try:
            if not option.is_visible():
                continue
            name = re.sub(r"\s+", " ", option.inner_text()).strip()
            available.append(name)
            if name == volume:
                target = option
        except Exception:
            continue
    if target is None:
        page.keyboard.press("Escape")
        raise SyncError(
            f"番茄后台没有分卷“{volume}”；当前可选：{', '.join(available) or '无'}。"
        )
    target.click()
    deadline = time.time() + 8
    while time.time() < deadline:
        page.wait_for_timeout(200)
        if current_manage_volume(page) == volume:
            # 分卷切换会重新请求章节表，留出稳定时间，空卷也能正常通过。
            page.wait_for_timeout(1200)
            return
    raise SyncError(f"切换到分卷“{volume}”超时。")


def scan_current_volume_pages(
    page: Any,
    config: dict[str, Any],
    number: int,
    volume: str | None = None,
    use_page_cache: bool = False,
    announce_cache_hit: bool = True,
    *,
    page_type: str = "1",
) -> tuple[Any, str] | None:
    visited: set[int] = set()
    limit = int(config["max_manage_pages"])

    def look(page_number: int) -> tuple[Any, str] | None:
        if page_number in visited:
            return None
        if len(visited) >= limit:
            raise SyncError(f"扫描达到 max_manage_pages，无法确认第{number}章是否存在。")
        visited.add(page_number)
        return (
            index_and_find_on_current_page(
                page, config, volume, page_number, number
            )
            if use_page_cache
            else chapter_row_on_current_page(page, number)
        )

    draft_pages = config.get("_draft_chapter_pages", {})
    cached_page = draft_pages.get(number) if page_type == "2" else (
        cached_chapter_page(config, volume, number) if use_page_cache else None
    )
    if cached_page is not None:
        if announce_cache_hit:
            print(f"章节页码索引命中：第{number}章位于{volume or '当前列表'}第{cached_page}页，直接跳转。")
        if goto_manage_page_number(page, cached_page):
            found = look(cached_page)
            if found:
                return found
        if page_type == "2":
            draft_pages.pop(number, None)
        else:
            forget_cached_chapter_page(config, volume, number)

    current = current_manage_page_number(page)
    found = look(current)
    if found:
        return found
    for _ in range(min(2, max(0, limit - len(visited)))):
        entries = indexed_chapter_rows_on_current_page(page)
        pages = [value for value, _, _ in pagination_items(page) if value is not None]
        guess = estimate_chapter_page(number, [entry[0] for entry in entries], current, max(pages, default=current))
        if guess is None or guess in visited or not goto_manage_page_number(page, guess):
            break
        current = guess
        found = look(current)
        if found:
            if page_type == "2":
                config.setdefault("_draft_chapter_pages", {})[number] = current
            return found

    # 草稿可能按更新时间排序，缺页、章号跳跃和估算失败时才回扫未核过的页。
    if current_manage_page_number(page) != 1 and not goto_manage_page_number(page, 1):
        raise SyncError(f"未能回到目录第一页，无法确认第{number}章是否存在。")
    for page_number in range(1, limit + 1):
        found = look(page_number)
        if found:
            if page_type == "2":
                config.setdefault("_draft_chapter_pages", {})[number] = page_number
            return found
        if not click_next_manage_page(page, page_number + 1):
            return None
    raise SyncError(f"扫描达到 max_manage_pages，无法确认第{number}章是否存在。")


def estimate_chapter_page(number: int, visible: list[int], current: int, last: int) -> int | None:
    if len(visible) < 2 or last <= 1:
        return None
    step = 1 if visible[-1] > visible[0] else -1
    if any((right - left) * step <= 0 for left, right in zip(visible, visible[1:])):
        return None
    # 以实际页首和页尾的章号差估算每页跨过多少章，适应升序、倒序及跳号。
    page_span = abs(visible[-1] - visible[0]) * len(visible)
    offset = (number - visible[0]) * step * (len(visible) - 1) // page_span
    candidate = min(last, max(1, current + offset))
    return candidate if candidate != current else None


def pagination_items(page: Any) -> list[tuple[int | None, str, Any]]:
    controls = page.locator(".arco-pagination-item, .byte-pagination-item")
    items = controls.evaluate_all(
        """nodes => nodes.flatMap((node, index) => node.getClientRects().length ?
            [[index, node.innerText.trim(), node.getAttribute('aria-label') || '']] : [])"""
    )
    return [(int(text) if text.isdecimal() else None, label, controls.nth(index))
            for index, text, label in items]


def selected_manage_page_number(page: Any) -> int | None:
    active = page.locator(
        ".arco-pagination-item-active, .byte-pagination-item-active, "
        "[aria-current='page']"
    )
    for label in active.all_inner_texts():
        text = label.strip()
        if text.isdigit():
            return int(text)
    return None


def current_manage_page_number(page: Any) -> int:
    return selected_manage_page_number(page) or 1


def goto_manage_page_number(page: Any, target_page: int) -> bool:
    if target_page <= 0:
        return False
    current = selected_manage_page_number(page)
    if current is None:
        return target_page == 1
    while current != target_page:
        controls = pagination_items(page)
        last_page = max((number for number, _, _ in controls if number is not None), default=current)
        options = []
        for number, label, locator in controls:
            if number is None:
                jump = re.fullmatch(r"向(前|后)\s*([0-9]+)\s*页", label)
                if jump is None:
                    continue
                direction = -1 if jump[1] == "前" else 1
                number = min(last_page, max(1, current + direction * int(jump[2])))
            if abs(number - target_page) < abs(current - target_page):
                options.append((number, locator))
        if not options:
            return False
        chosen, control = min(options, key=lambda choice: abs(choice[0] - target_page))
        click_manage_page_control(page, control, chosen)
        current = chosen
    return True


def next_manage_page_control(page: Any) -> Any | None:
    candidates = page.locator(
        ".arco-pagination-item-next, .byte-pagination-item-next, "
        "button[aria-label='下一页'], button[title='下一页'], li[aria-label='下一页']"
    )
    next_button = visible_locator(candidates)
    if next_button is None:
        return None
    disabled = next_button.get_attribute("disabled") is not None
    aria_disabled = next_button.get_attribute("aria-disabled") == "true"
    classes = next_button.get_attribute("class") or ""
    if disabled or aria_disabled or "disabled" in classes.lower():
        return None
    return next_button


def click_next_manage_page(page: Any, target_page: int | None = None) -> bool:
    control = next_manage_page_control(page)
    if control is None:
        return False
    if target_page is None:
        selected = selected_manage_page_number(page)
        target_page = selected + 1 if selected is not None else None
    click_manage_page_control(page, control, target_page)
    return True


def is_writer_get(response: Any, path: str, **params: str | int) -> bool:
    url = urllib.parse.urlsplit(response.url)
    if url.scheme != "https" or url.hostname != "fanqienovel.com" or url.path != path:
        return False
    query = urllib.parse.parse_qs(url.query)
    return response.request.method == "GET" and all(
        query.get(key) == [str(value)] for key, value in params.items()
    )


def writer_list_data(response: Any, label: str) -> dict[str, Any]:
    if not response.ok:
        raise SyncError(f"番茄{label}读取失败（HTTP {response.status}）。")
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise SyncError(f"番茄{label}未返回有效结果。")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SyncError(f"番茄{label}返回的数据无法识别。")
    return data


def catalog_page_rows(response: Any, rows_key: str, label: str) -> tuple[list[dict[str, Any]], int]:
    data = writer_list_data(response, label)
    items = data.get(rows_key)
    count = data.get("total_count")
    if type(count) is not int or count < 0 or not isinstance(items, list) or any(
        not isinstance(item, dict) for item in items
    ):
        raise SyncError(f"番茄{label}缺少可用的分页数据。")
    return items, count


def wait_for_catalog_rows(page: Any, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    first = rows[0]
    item_id = str(first.get("item_id", ""))
    title = first.get("title")
    if isinstance(title, str) and title.strip():
        marker = page.get_by_text(title.strip(), exact=True)
    else:
        marker = None
    if re.fullmatch(r"[0-9]+", item_id):
        link = page.locator(
            f"tr a[href*='/preview/'][href$='&{item_id}'], "
            f"tr a[href*='/publish/{item_id}/']"
        )
        marker = link if marker is None else link.or_(marker)
    if marker is not None:
        marker.first.wait_for(state="visible", timeout=CATALOG_TIMEOUT_MS)


def click_manage_page_control(page: Any, control: Any, target_page: int | None = None) -> Any:
    address = urllib.parse.urlsplit(page.url)
    book = re.match(r"^/main/writer/chapter-manage/([0-9]+)(?:[&/]|$)", urllib.parse.unquote(address.path))
    page_type = urllib.parse.parse_qs(address.query).get("type", ["1"])[0]
    if not is_writer_route(page.url) or not book or page_type not in {"1", "2"}:
        raise SyncError("未在本书的番茄目录中，无法切换页码。")
    path, rows_key = (DRAFT_LIST_PATH, "draft_list") if page_type == "2" else (CHAPTER_LIST_PATH, "item_list")
    filters: dict[str, str | int] = {"book_id": book[1]}
    if target_page is not None:
        filters["page_index"] = target_page - 1
    previous = selected_manage_page_number(page)
    with page.expect_response(
        lambda reply: is_writer_get(reply, path, **filters),
        timeout=CATALOG_TIMEOUT_MS,
    ) as arrived:
        control.click(timeout=CATALOG_TIMEOUT_MS)
    response = arrived.value
    items, _ = catalog_page_rows(response, rows_key, "目录页")
    wait_for_catalog_rows(page, items)
    current = selected_manage_page_number(page)
    if target_page is not None and current is not None and current != target_page:
        raise SyncError(f"目录返回了第{target_page}页，但页面未切换到该页。")
    if target_page is None and previous is not None and previous == current:
        raise SyncError("番茄目录点击下一页后页码没有变化。")
    return response


def read_catalog_pages(
    page: Any,
    first_response: Any,
    max_pages: int,
    path: str,
    rows_key: str,
    label: str,
    *,
    on_page: Callable[[int, list[dict[str, Any]]], None] | None = None,
    **filters: str | int,
) -> list[dict[str, Any]]:
    # 完整目录只收集一次，核对总数和身份后再留下各页索引。
    response = first_response
    rows: list[dict[str, Any]] = []
    pages: list[list[dict[str, Any]]] = []
    seen_ids: set[str] = set()
    total = None
    for index in range(max_pages):
        items, count = catalog_page_rows(response, rows_key, label)
        if total is not None and count != total:
            raise SyncError(f"番茄{label}在读取期间发生变化，请重新同步。")
        total = count
        for row in items:
            item_id = str(row.get("item_id") or "")
            if item_id and item_id in seen_ids:
                raise SyncError(f"番茄{label}分页出现重复章节 ID，请重新读取。")
            if item_id:
                seen_ids.add(item_id)
        rows.extend(items)
        pages.append(items)
        if len(rows) == total:
            if on_page:
                for page_number, entries in enumerate(pages, 1):
                    on_page(page_number, entries)
            return rows
        if len(rows) > total or not items:
            raise SyncError(f"番茄{label}分页与总条数不一致。")
        if index + 1 == max_pages:
            break
        if index == 0:
            wait_for_catalog_rows(page, items)
        control = next_manage_page_control(page)
        if control is None:
            raise SyncError(f"番茄{label}还有未读取的条目，页面无法继续翻页。")
        response = click_manage_page_control(page, control, index + 2)
        if not is_writer_get(response, path, page_index=index + 1, **filters):
            raise SyncError(f"番茄{label}的下一页与当前筛选不一致。")
    raise SyncError(f"番茄{label}超过 max_manage_pages，无法确认完整目录。")


def read_published_catalog(page: Any, config: dict[str, Any]) -> list[dict[str, Any]]:
    book_id = config["book_id"]
    with (
        page.expect_response(
            lambda reply: is_writer_get(reply, VOLUME_LIST_PATH, book_id=book_id),
            timeout=CATALOG_TIMEOUT_MS,
        ) as volumes_reply,
        page.expect_response(
            lambda reply: is_writer_get(reply, CHAPTER_LIST_PATH, page_index=0, status=0),
            timeout=CATALOG_TIMEOUT_MS,
        ) as chapters_reply,
    ):
        page.goto(manage_url(config), wait_until="commit", timeout=CATALOG_TIMEOUT_MS)

    volumes = writer_list_data(volumes_reply.value, "分卷目录").get("volume_list")
    if not isinstance(volumes, list) or not volumes:
        raise SyncError("无法确认番茄章节列表对应的分卷。")
    names_by_id = {}
    for volume in volumes:
        if not isinstance(volume, dict) or str(volume.get("book_id")) != book_id:
            raise SyncError("番茄分卷目录与本书书号不匹配。")
        volume_id = str(volume.get("volume_id"))
        name = volume.get("volume_name")
        if not volume_id.isdigit() or not isinstance(name, str) or not name.strip():
            raise SyncError("番茄分卷缺少可识别的编号或名称。")
        names_by_id[volume_id] = " ".join(name.split())
    if len(names_by_id) != len(volumes) or len(set(names_by_id.values())) != len(volumes):
        raise SyncError("番茄分卷目录存在重复编号或名称。")

    response = chapters_reply.value
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(response.url).query)
    first_volume_id = query.get("volume_id", [""])[0]
    if first_volume_id not in names_by_id:
        raise SyncError("章节列表与番茄分卷目录不匹配。")
    def read_volume(reply: Any, volume_id: str) -> list[dict[str, Any]]:
        def remember(page_number: int, entries: list[dict[str, Any]]) -> None:
            numbers = [number for row in entries if (number := chapter_number_from_catalog(row)) is not None]
            remember_chapter_pages(config, names_by_id[volume_id], page_number, numbers)

        return read_catalog_pages(
            page, reply, config["max_manage_pages"], CHAPTER_LIST_PATH, "item_list", "章节列表",
            on_page=remember, book_id=book_id, status=0, volume_id=volume_id,
        )

    rows = read_volume(response, first_volume_id)
    for volume_id, name in names_by_id.items():
        if volume_id == first_volume_id:
            continue
        with page.expect_response(
            lambda reply: is_writer_get(reply, CHAPTER_LIST_PATH, page_index=0, status=0, volume_id=volume_id),
            timeout=CATALOG_TIMEOUT_MS,
        ) as volume_reply:
            select_manage_volume(page, name)
        rows.extend(read_volume(volume_reply.value, volume_id))
    return rows


def read_draft_catalog(page: Any, config: dict[str, Any]) -> list[dict[str, Any]]:
    book_id = config["book_id"]
    with page.expect_response(
        lambda reply: is_writer_get(reply, DRAFT_LIST_PATH, page_index=0, book_id=book_id),
        timeout=CATALOG_TIMEOUT_MS,
    ) as drafts_reply:
        page.goto(manage_url(config, "2"), wait_until="commit", timeout=CATALOG_TIMEOUT_MS)
    draft_index: dict[str, Any] = {}
    rows = read_catalog_pages(
        page, drafts_reply.value, config["max_manage_pages"], DRAFT_LIST_PATH,
        "draft_list", "草稿箱", book_id=book_id,
        on_page=lambda page_number, entries: remember_draft_pages(draft_index, page_number, entries),
    )
    config.update(draft_index)
    return rows


def index_catalog(rows: Iterable[dict[str, Any]], label: str) -> dict[int, dict[str, Any]]:
    result = {}
    for row in rows:
        number = chapter_number_from_catalog(row, label)
        if number is None:
            # 草稿箱可能有作者尚未填写章号的临时草稿。
            if label == "草稿箱":
                continue
            raise SyncError(f"番茄{label}存在无法识别章号的条目。")
        if number in result:
            raise SyncError(f"番茄{label}中第{number}章有多个条目，请核对目标后再同步。")
        result[number] = row
    return result


def find_chapter_row(
    page: Any,
    config: dict[str, Any],
    number: int,
    page_type: str = "1",
    announce_cache_hits: bool = True,
) -> tuple[Any, str]:
    goto_page(page, manage_url(config, page_type))
    if not is_logged_in(page):
        raise SyncError("番茄登录态无效，请先运行 login。")
    dismiss_guides(page)

    # 草稿箱是全卷合并列表，没有分卷选择器；打开草稿后再核对所属卷。
    if page_type == "2":
        found = scan_current_volume_pages(
            page, config, number, announce_cache_hit=announce_cache_hits, page_type="2"
        )
        if found:
            return found
        raise ChapterNotFound(f"草稿箱未找到第{number}章。")

    volumes = list_manage_volumes(page)
    desired = volume_for_chapter(config, number)
    if desired and desired not in volumes:
        raise SyncError(
            f"第{number}章配置到分卷“{desired}”，但番茄后台没有该分卷。"
        )
    cache_enabled = published_lookup_cache_enabled(config)
    cached_location = cached_chapter_location(config, number) if cache_enabled else None
    if cached_location is not None:
        cached_volume, cached_page = cached_location
        if cached_volume is None or cached_volume in volumes:
            if cached_volume is not None:
                select_manage_volume(page, cached_volume)
            if announce_cache_hits:
                print(
                    f"章节索引命中：第{number}章位于"
                    f"{cached_volume or '默认分卷'}第{cached_page}页，直接跳转。"
                )
            found = scan_current_volume_pages(
                page,
                config,
                number,
                volume=cached_volume,
                use_page_cache=True,
                announce_cache_hit=False,
            )
            if found:
                if desired and cached_volume != desired:
                    raise VolumeMismatch(
                        f"第{number}章实际位于“{cached_volume}”，配置要求“{desired}”。"
                    )
                return found
    ordered = list(volumes)
    if desired:
        ordered = [desired, *[volume for volume in volumes if volume != desired]]
    if not ordered:
        # 兼容尚未启用分卷控件的旧页面。
        found = scan_current_volume_pages(
            page,
            config,
            number,
            volume=None,
            use_page_cache=cache_enabled,
            announce_cache_hit=announce_cache_hits,
        )
        if found:
            return found
    else:
        for volume in ordered:
            select_manage_volume(page, volume)
            found = scan_current_volume_pages(
                page,
                config,
                number,
                volume=volume,
                use_page_cache=cache_enabled,
                announce_cache_hit=announce_cache_hits,
            )
            if not found:
                continue
            if desired and volume != desired:
                raise VolumeMismatch(
                    f"第{number}章实际位于“{volume}”，配置要求“{desired}”；"
                    "已停止，避免在错误分卷修改或创建重名章节。"
                )
            return found
    location = "草稿箱" if page_type == "2" else "已发布章节"
    raise ChapterNotFound(f"{location}未找到第{number}章。")


def editor_volume(page: Any, config: dict[str, Any]) -> str | None:
    # 编辑器顶部会把“书名 + 卷名”渲染在同一文本节点中，因此不能只依赖
    # get_by_text(..., exact=True)。优先从页面开头的可见文本识别完整卷名。
    body_text = page.locator("body").inner_text()
    header_text = "\n".join(body_text.splitlines()[:12])
    for rule in config.get("volume_rules", []):
        name = str(rule["volume"])
        if name in header_text:
            return name
        with contextlib.suppress(Exception):
            if visible_locator(page.get_by_text(name, exact=True)) is not None:
                return name
    return None


def assert_editor_volume(page: Any, config: dict[str, Any], chapter: Chapter) -> str | None:
    desired = volume_for_chapter(config, chapter.number)
    if not desired:
        return None
    actual = editor_volume(page, config)
    if actual != desired:
        raise VolumeMismatch(
            f"第{chapter.number}章编辑器所属分卷为“{actual or '无法识别'}”，"
            f"配置要求“{desired}”；已停止，正文尚未填写。"
        )
    return actual


def open_existing_editor(
    page: Any,
    config: dict[str, Any],
    chapter: Chapter,
    page_type: str = "1",
    *,
    restore_draft: bool = True,
) -> Any:
    row, row_text = find_chapter_row(page, config, chapter.number, page_type)
    if re.search(r"不可编辑|禁止修改", row_text):
        raise SyncError(f"第{chapter.number}章当前不可编辑：{row_text}")

    links = row.locator("a[href*='/publish/']")
    for index in range(links.count()):
        link = links.nth(index)
        if not link.is_visible():
            continue
        href = link.get_attribute("href")
        if href:
            goto_page(page, urllib.parse.urljoin(page.url, href))
            if restore_draft:
                continue_latest_draft(page)
            dismiss_guides(page)
            assert_editor_volume(page, config, chapter)
            return page

    edit = visible_locator(
        row.locator(
            "button:has-text('编辑'), a:has-text('编辑'), button:has-text('修改'), "
            "a:has-text('修改'), [aria-label*='编辑'], [title*='编辑']"
        )
    )
    if edit is None:
        raise SyncError(
            f"找到第{chapter.number}章，但没有安全可识别的编辑入口；已拒绝盲点最后一个图标。"
        )
    pages_before = list(page.context.pages)
    edit.click()
    page.wait_for_timeout(2500)
    new_pages = [item for item in page.context.pages if item not in pages_before]
    editor_page = new_pages[-1] if new_pages else page
    wait_for_page(editor_page)
    if restore_draft:
        continue_latest_draft(editor_page)
    dismiss_guides(editor_page)
    assert_editor_volume(editor_page, config, chapter)
    return editor_page


def open_editor_for_change(
    page: Any,
    config: dict[str, Any],
    change: Change,
    allow_create_missing: bool,
    missing_to_draft: bool,
) -> tuple[Any, bool, str]:
    chapter = change.chapter
    assert chapter is not None
    try:
        return open_existing_editor(page, config, chapter, "1"), False, "published"
    except ChapterNotFound:
        if missing_to_draft:
            # open_draft_editor 会优先编辑同章节号草稿；没有时才新建。
            return open_draft_editor(page, config, chapter), True, "draft"
        try:
            return open_existing_editor(page, config, chapter, "2"), True, "draft"
        except ChapterNotFound as exc:
            if not allow_create_missing:
                raise RemoteChapterMissing(
                    f"第{chapter.number}章存在于 Git，但番茄已发布区和草稿箱都不存在。"
                    "可使用 --missing-to-draft 保存为草稿，或显式传入 "
                    "--allow-create-missing 创建发布章节。"
                ) from exc
            return open_new_editor(page, config, chapter), True, "published"


def open_new_editor(page: Any, config: dict[str, Any], chapter: Chapter) -> Any:
    goto_page(page, manage_url(config))
    if not is_logged_in(page):
        raise SyncError("番茄登录态无效，请先运行 login。")
    dismiss_guides(page)
    desired = volume_for_chapter(config, chapter.number)
    if desired:
        select_manage_volume(page, desired)
    button = visible_locator(page.get_by_role("button", name="新建章节"))
    if button is None:
        button = visible_locator(page.get_by_text("新建章节", exact=True))
    if button is None:
        raise SyncError("章节管理页未找到“新建章节”。")
    pages_before = list(page.context.pages)
    button.click()
    page.wait_for_timeout(2500)
    new_pages = [item for item in page.context.pages if item not in pages_before]
    editor_page = new_pages[-1] if new_pages else page
    wait_for_page(editor_page)
    dismiss_guides(editor_page)
    assert_editor_volume(editor_page, config, chapter)
    return editor_page


def open_draft_editor(
    page: Any, config: dict[str, Any], chapter: Chapter, reuse_blank: bool = False
) -> Any:
    goto_page(page, manage_url(config, "2"))
    if not is_logged_in(page):
        raise SyncError("番茄登录态无效，请先运行 login。")
    dismiss_guides(page)

    row = None
    found = scan_current_volume_pages(page, config, chapter.number, page_type="2")
    if found:
        row = found[0]
    elif reuse_blank:
        goto_page(page, manage_url(config, "2"))
        blank_rows = page.locator("tr").filter(has_text=re.compile(r"未命名草稿"))
        row = visible_locator(blank_rows)

    if row is not None:
        link = visible_locator(row.locator("a[href*='/publish/']"))
        if link is None:
            raise SyncError("草稿行存在，但未找到安全可识别的编辑链接。")
        href = link.get_attribute("href")
        if not href:
            raise SyncError("草稿编辑链接缺少 href。")
        goto_page(page, urllib.parse.urljoin(page.url, href))
        continue_latest_draft(page)
        dismiss_guides(page)
        for _ in range(3):
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
        assert_editor_volume(page, config, chapter)
        return page

    return open_new_draft_editor(page, config, chapter, new_draft_url(page, config))


def assert_book_editor_url(address: str, config: dict[str, Any]) -> None:
    url = urllib.parse.urlsplit(address)
    base = f"/main/writer/{config['book_id']}/publish/"
    if not is_writer_route(address) or not url.path.startswith(base):
        raise SyncError("编辑入口没有指向本书，停止同步。")


def new_draft_url(page: Any, config: dict[str, Any]) -> str:
    links = page.locator("a[href*='/publish/'][href*='newdraft']")
    links.first.wait_for(state="visible", timeout=10_000)
    new_link = visible_locator(links)
    if new_link is None:
        raise SyncError("草稿箱未找到“新建草稿”链接。")
    href = new_link.get_attribute("href")
    if not href:
        raise SyncError("新建草稿链接缺少 href。")
    address = urllib.parse.urljoin(page.url, href)
    assert_book_editor_url(address, config)
    return address


def open_new_draft_editor(
    page: Any, config: dict[str, Any], chapter: Chapter, address: str
) -> Any:
    goto_page(page, address)
    assert_book_editor_url(page.url, config)
    continue_latest_draft(page)
    dismiss_guides(page)
    for _ in range(3):
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)
    assert_new_draft_editor_opened(page, chapter)
    print(f"草稿箱没有第{chapter.number}章，已进入新建草稿编辑器。")
    return page


def assert_new_draft_editor_opened(page: Any, chapter: Chapter) -> None:
    parsed = urllib.parse.urlparse(page.url)
    enter_from = urllib.parse.parse_qs(parsed.query).get("enter_from", [])
    if "/publish/" not in parsed.path or "newdraft" not in enter_from:
        raise SyncError(
            f"点击“新建草稿”后没有进入新草稿编辑器：{page.url}；"
            f"第{chapter.number}章尚未填写。"
        )
    # 番茄会把 /publish/?enter_from=newdraft 重定向到带草稿 ID 的地址；
    # URL 参数和可见正文编辑器同时成立，才允许继续写入。
    try:
        main_editor(page)
    except SyncError as exc:
        raise SyncError(
            f"已打开新草稿地址，但第{chapter.number}章的正文编辑器没有出现。"
        ) from exc


def main_editor(page: Any) -> Any:
    editors = page.locator('[contenteditable="true"]')
    candidates: list[tuple[int, int, Any]] = []
    for index in range(editors.count()):
        editor = editors.nth(index)
        try:
            box = editor.bounding_box()
            if not editor.is_visible() or not box or box["width"] < 300 or box["height"] < 80:
                continue
            classes = editor.get_attribute("class") or ""
            prose_score = 1 if "ProseMirror" in classes else 0
            candidates.append((prose_score, int(box["width"] * box["height"]), editor))
        except Exception:
            continue
    if not candidates:
        raise SyncError("未找到可见的正文编辑器。")
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


SET_EDITOR_HTML_JS = r"""
lines => {
  const paragraphs = lines.map(line => {
    const paragraph = document.createElement("p");
    paragraph.replaceChildren(line);
    return paragraph;
  });
  const container = document.createElement("div");
  container.replaceChildren(...paragraphs);
  window.adapter.setHTML(container.innerHTML, { silent: false });
}
"""


READ_EDITOR_JS = r"""
el => {
  const clone = el.cloneNode(true);
  clone.querySelectorAll('.ProseMirror-widget, .syl-placeholder, [contenteditable="false"]')
    .forEach(node => node.remove());
  const paragraphs = clone.querySelectorAll('p');
  if (paragraphs.length) return Array.from(paragraphs).map(p => p.textContent || '').join('\n');
  return clone.innerText || clone.textContent || '';
}
"""


def fill_editor(page: Any, chapter: Chapter, is_new: bool) -> None:
    if is_new:
        serial = visible_locator(page.locator("input[inputmode='numeric'], input.serial-input"))
        if serial is None:
            serial = visible_locator(page.get_by_placeholder("章节号"))
        if serial is None:
            raise SyncError("新建章节时未找到章节号输入框。")
        serial.fill(str(chapter.number))

    title = visible_locator(page.locator("input[placeholder*='标题'], input[placeholder*='章节名']"))
    if title is None:
        raise SyncError("未找到章节标题输入框。")
    title.fill(chapter.title)

    editor = main_editor(page)
    upload_body = platform_body(chapter.body)
    page.wait_for_function("() => typeof window.adapter?.setHTML === 'function'", timeout=10_000)
    page.evaluate(SET_EDITOR_HTML_JS, upload_body.split("\n"))
    read_back = normalize_text(editor.evaluate(READ_EDITOR_JS))
    expected = upload_body
    if read_back != expected:
        mismatch = next(
            (index for index, pair in enumerate(zip(read_back, expected)) if pair[0] != pair[1]),
            min(len(read_back), len(expected)),
        )
        raise SyncError(
            f"第{chapter.number}章正文回读不一致，首个差异位置 {mismatch}，"
            f"期望 {len(expected)} 字符，实际 {len(read_back)} 字符。"
        )


def wait_for_draft_editor_ready(page: Any) -> None:
    ready = page.locator("button.auto-editor-save-btn:enabled:visible")
    recovery = page.get_by_text(re.compile(r"有刚刚更新的(?:草稿|章节)"))
    # 按钮同时等待初始请求和缓存检查完成，正文编辑器本身可能更早出现。
    for _ in range(3):
        dismiss_guides(page)
        ready.or_(recovery).first.wait_for(timeout=15_000)
        if not continue_latest_draft(page) and ready.count():
            return
    raise SyncError("草稿恢复结束后，编辑器仍未进入可保存状态。")


def fill_with_recovery(page: Any, chapter: Chapter, is_new: bool) -> None:
    for attempt in range(3):
        continue_latest_draft(page)
        dismiss_guides(page)
        if current_draft_editor_url(page):
            wait_for_draft_editor_ready(page)
        fill_editor(page, chapter, is_new)
        page.wait_for_timeout(1200)
        if not continue_latest_draft(page):
            return
        if attempt == 2:
            break
    raise SyncError("草稿恢复弹窗连续出现，已停止以避免覆盖错误版本。")


def draft_save_in_progress(page: Any) -> bool:
    return (
        visible_locator(page.get_by_text("保存中", exact=True)) is not None
        or page.locator("button.auto-editor-save-btn.arco-btn-loading:visible").count() > 0
    )


def wait_for_draft_save_idle(page: Any, timeout_ms: int = 6000) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    while draft_save_in_progress(page):
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(200)
    return True


def save_draft(page: Any, chapter: Chapter) -> None:
    button = visible_locator(page.get_by_role("button", name="存草稿"))
    if button is None:
        button = visible_locator(page.locator("button:has-text('存草稿')"))
    if button is None:
        raise SyncError("未找到“存草稿”按钮。")
    item_id = urllib.parse.urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1]
    if not item_id.isdigit():
        raise SyncError(f"第{chapter.number}章草稿没有可核对的后台 ID。")

    try:
        button.wait_for(state="visible", timeout=10_000)
        if not wait_for_draft_save_idle(page):
            raise SyncError("草稿持续显示“保存中”超过6秒，已停止避免中断保存。")
        replies = []

        def capture_reply(reply):
            if is_draft_save_response(reply, item_id):
                replies.append(reply)

        # 自动保存可能只落下标题或正文。点存草稿，等页面结束保存，再由调用者重新读取服务器。
        page.on("response", capture_reply)
        try:
            button.click(timeout=10_000)
            if not wait_for_draft_save_idle(page):
                raise SyncError("番茄仍在保存草稿，本章未完成回读。")
            for response in replies:
                if not response.ok or response.json().get("code") != 0:
                    raise SyncError(f"番茄未确认第{chapter.number}章草稿的完整保存。")
        finally:
            page.remove_listener("response", capture_reply)
    except Exception as exc:
        if isinstance(exc, SyncError):
            raise
        raise SyncError(f"保存第{chapter.number}章草稿失败：{exc}") from exc
    body_text = page.locator("body").inner_text()
    failure = re.search(r"保存失败|操作失败|网络异常", body_text)
    if failure:
        raise SyncError(f"番茄页面报告草稿保存失败：{failure.group(0)}")


def is_draft_save_response(response: Any, item_id: str) -> bool:
    url = urllib.parse.urlsplit(response.url)
    if (url.scheme, url.hostname, url.path.rstrip("/"), response.request.method) != (
        "https", "fanqienovel.com", DRAFT_SAVE_PATH, "POST"
    ):
        return False
    payload = response.request.post_data_json
    return isinstance(payload, dict) and str(payload.get("item_id")) == item_id


def verify_open_editor_exact(
    page: Any, config: dict[str, Any], chapter: Chapter, location: str
) -> None:
    assert_editor_volume(page, config, chapter)
    remote_title, remote_body, remote_serial = read_open_editor(page)
    expected_body = platform_body(chapter.body)
    if remote_body != expected_body:
        raise SyncError(
            f"第{chapter.number}章{location}正文与本地不一致："
            f"本地上传文本 {len(expected_body)} 字符，远端 {len(remote_body)} 字符。"
        )
    if remote_title != chapter.title:
        raise SyncError(
            f"第{chapter.number}章{location}标题不一致："
            f"期望“{chapter.title}”，实际“{remote_title}”。"
        )
    if remote_serial != str(chapter.number):
        raise SyncError(
            f"第{chapter.number}章{location}章节号不一致："
            f"期望 {chapter.number}，实际 {remote_serial or '空'}。"
        )


def read_open_editor(page: Any) -> tuple[str, str, str]:
    editor = main_editor(page)
    body = normalize_text(editor.evaluate(READ_EDITOR_JS))
    title_input = visible_locator(
        page.locator("input[placeholder*='标题'], input[placeholder*='章节名']")
    )
    serial_input = visible_locator(
        page.locator("input[inputmode='numeric'], input.serial-input")
    )
    title = title_input.input_value() if title_input else ""
    serial = serial_input.input_value() if serial_input else ""
    return title, body, serial


def find_saved_draft_row(
    page: Any, config: dict[str, Any], chapter: Chapter
) -> tuple[Any, str]:
    last_error: ChapterNotFound | None = None
    for delay_ms in DRAFT_VERIFY_RETRY_DELAYS_MS:
        if delay_ms:
            print(
                f"服务器草稿列表暂未出现第{chapter.number}章，"
                f"{delay_ms / 1000:g}秒后重试。"
            )
            page.wait_for_timeout(delay_ms)
        try:
            return find_chapter_row(page, config, chapter.number, "2")
        except ChapterNotFound as exc:
            last_error = exc
    raise SyncError(
        f"保存后服务器草稿列表仍未出现第{chapter.number}章；"
        "可能是保存请求尚未落库，请重新运行同步，脚本会优先复用同章草稿。"
    ) from last_error


def current_draft_editor_url(page: Any) -> str | None:
    parsed = urllib.parse.urlparse(page.url)
    enter_from = urllib.parse.parse_qs(parsed.query).get("enter_from", [])
    if not re.search(r"/publish/\d+/?$", parsed.path):
        return None
    if not any(value in ("newdraft", "modifydraft") for value in enter_from):
        return None
    return page.url


def verify_draft_exact(page: Any, config: dict[str, Any], chapter: Chapter) -> str:
    editor_url = current_draft_editor_url(page)
    if editor_url:
        print(f"正在从服务器原地回读第{chapter.number}章草稿。")
        address = urllib.parse.urlsplit(editor_url)
        saved_url = urllib.parse.urlunsplit(address._replace(query="enter_from=modifydraft", fragment=""))
        goto_page(page, saved_url)
        if urllib.parse.urlsplit(page.url).path.rstrip("/") != address.path.rstrip("/"):
            raise SyncError(f"第{chapter.number}章草稿回读进入了另一条草稿。")
        # 不点击“继续编辑”，避免用浏览器本地恢复内容冒充服务器版本。
        verify_open_editor_exact(page, config, chapter, "草稿")
        return f"第{chapter.number}章 {chapter.title} 草稿（服务器原地回读已验证）"

    # adopt / verify-draft 等命令从管理页开始，没有当前草稿 ID，才走列表定位。
    row, row_text = find_saved_draft_row(page, config, chapter)
    link = visible_locator(row.locator("a[href*='/publish/']"))
    if link is None or not link.get_attribute("href"):
        raise SyncError("草稿行没有安全可识别的编辑链接。")
    goto_page(page, urllib.parse.urljoin(page.url, link.get_attribute("href")))
    page.wait_for_timeout(1200)
    continue_latest_draft(page)
    verify_open_editor_exact(page, config, chapter, "草稿")
    return row_text


def screenshot(page: Any, config: dict[str, Any], chapter: Chapter, suffix: str) -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = config["artifact_dir"] / f"{stamp}_chapter_{chapter.number}_{suffix}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(path), full_page=True)
    return path


def visible_dialogs(page: Any) -> list[Any]:
    dialogs = page.locator('[role="dialog"], .arco-modal, .byte-modal')
    result: list[Any] = []
    for index in range(dialogs.count()):
        dialog = dialogs.nth(index)
        with contextlib.suppress(Exception):
            if dialog.is_visible():
                result.append(dialog)
    return result


def is_intermediate_publish_dialog(text: str) -> bool:
    return bool(INTERMEDIATE_PUBLISH_DIALOG_RE.search(text))


def reach_final_modal(page: Any, chapter: Chapter) -> Any:
    next_button = visible_locator(page.get_by_text("下一步", exact=True))
    if next_button is None:
        next_button = visible_locator(page.locator(".publish-button.auto-editor-next"))
    if next_button is None:
        raise SyncError("未找到“下一步”按钮。")
    next_button.click()
    page.wait_for_timeout(1000)

    for _ in range(15):
        dialogs = visible_dialogs(page)
        for dialog in reversed(dialogs):
            text = re.sub(r"\s+", " ", dialog.inner_text()).strip()
            confirm = visible_locator(dialog.get_by_text("确认发布", exact=True))
            if confirm is not None:
                if chapter.title not in text and f"第{chapter.number}章" not in text:
                    raise SyncError(f"最终发布弹窗与目标章节不匹配：{text[:250]}")
                return dialog

        progressed = False
        for dialog in reversed(dialogs):
            text = re.sub(r"\s+", " ", dialog.inner_text()).strip()
            if not is_intermediate_publish_dialog(text):
                continue
            for label in ("提交", "继续发布", "确定", "确认"):
                button = visible_locator(dialog.get_by_text(label, exact=True))
                if button:
                    button.click()
                    page.wait_for_timeout(800)
                    progressed = True
                    break
            if progressed:
                break
        if not progressed:
            page.wait_for_timeout(700)
    raise SyncError("未到达最终发布确认弹窗。")


def set_ai_declaration(modal: Any, config: dict[str, Any]) -> None:
    declaration = config.get("ai_declaration")
    if declaration not in ("yes", "no"):
        raise SyncError(
            "apply 前必须在配置中将 ai_declaration 明确设为 yes 或 no，脚本不会替作者猜测。"
        )
    label = "是" if declaration == "yes" else "否"
    candidates = modal.locator("label, [role='radio'], .arco-radio, .arco-radio-wrapper")
    target = visible_locator(candidates.filter(has_text=re.compile(rf"^\s*{label}(?:\s|$)")))
    if target is None:
        target = visible_locator(modal.get_by_text(label, exact=True))
    if target is None:
        raise SyncError(f"最终弹窗未找到 AI 声明选项“{label}”。")
    target.click()


def submit_and_verify(
    page: Any,
    config: dict[str, Any],
    chapter: Chapter,
    new_published: bool = False,
    *,
    capture_evidence: bool = True,
    previous_title: str | None = None,
) -> str:
    modal = reach_final_modal(page, chapter)
    set_ai_declaration(modal, config)
    if capture_evidence:
        screenshot(page, config, chapter, "before_confirm")
    confirm = visible_locator(modal.get_by_text("确认发布", exact=True))
    if confirm is None:
        raise SyncError("最终弹窗的“确认发布”按钮消失。")
    confirm.click()
    page.wait_for_timeout(2500)
    for dialog in visible_dialogs(page):
        still_open = False
        with contextlib.suppress(Exception):
            still_open = dialog.is_visible() and "确认发布" in dialog.inner_text()
        if still_open:
            raise SyncError("点击确认发布后弹窗仍未关闭。")
    body_text = page.locator("body").inner_text()
    error_match = re.search(r"发布失败|提交失败|操作失败|网络异常|内容不适合", body_text)
    if error_match:
        raise SyncError(f"番茄页面报告失败：{error_match.group(0)}")

    if new_published:
        config.pop("_published_page_index", None)
        config.pop("_published_chapter_locations", None)
    _, row_text = find_chapter_row(
        page, config, chapter.number, announce_cache_hits=False
    )
    reviewing_revision = bool(previous_title and previous_title in row_text and "修改审核中" in row_text)
    if chapter.title not in row_text and not reviewing_revision:
        raise SyncError(f"提交后章节行不匹配：{row_text}")
    if not STATUS_RE.search(row_text):
        raise SyncError(f"提交后找到了章节，但无法确认状态：{row_text}")
    if capture_evidence:
        screenshot(page, config, chapter, "verified")
    return row_text


def mark_success(
    config: dict[str, Any],
    state: dict[str, Any],
    root: Path,
    chapter: Chapter,
    row_text: str,
    remote_target: str = "published",
) -> None:
    state["chapters"][str(chapter.number)] = {
        "title": chapter.title,
        "hash": chapter.digest,
        "characters": len(chapter.body),
        "volume": volume_for_chapter(config, chapter.number),
        "verified_at": now_iso(),
        "git_commit": git_commit(root),
        "remote_row_text": row_text,
        "remote_target": remote_target,
    }
    state.setdefault("ignored_deleted_chapters", {}).pop(str(chapter.number), None)
    state["updated_at"] = now_iso()
    save_json(config["state_file"], state)


def mark_successful_commit(config: dict[str, Any], state: dict[str, Any], root: Path) -> None:
    state["last_successful_git_commit"] = git_commit(root)
    state["updated_at"] = now_iso()
    save_json(config["state_file"], state)


def command_plan(args: argparse.Namespace, config: dict[str, Any]) -> int:
    root, _, changes = calculate_changes(config, include_all=args.all)
    changes = filter_changes(changes, parse_chapter_selection(args.chapters))
    unrecorded = [change.number for change in changes if is_unrecorded(change)]
    if unrecorded:
        print(f"{len(unrecorded)} 章没有同步记录（第{chapter_ranges(unrecorded)}章）。")
        print("离线计划按本地记录计算。")
    displayed = changes if args.chapters else [change for change in changes if not is_unrecorded(change)]
    if displayed or not unrecorded:
        print_plan(displayed)
    if not args.no_write:
        plan_path = write_plan(config, root, changes)
        print(f"\n计划已写入：{plan_path}")
    if any(change.kind == "deleted" for change in changes):
        print("检测到删除/重编号，apply 会拒绝执行。")
        return 2
    return 0


def command_baseline(args: argparse.Namespace, config: dict[str, Any]) -> int:
    if not args.accept_current:
        raise SyncError("baseline 必须显式传入 --accept-current。")
    root, current, _ = current_and_baseline(config)
    state = load_state(config)
    for chapter in current.values():
        state["chapters"][str(chapter.number)] = {
            "title": chapter.title,
            "hash": chapter.digest,
            "characters": len(chapter.body),
            "volume": volume_for_chapter(config, chapter.number),
            "verified_at": None,
            "git_commit": git_commit(root),
            "remote_row_text": "baseline accepted locally; not remotely verified",
        }
    state["updated_at"] = now_iso()
    save_json(config["state_file"], state)
    print(f"已将 {len(current)} 章标记为本地基线：{config['state_file']}")
    return 0


def ensure_writer_login(page: Any) -> None:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    timeout_message = "加载番茄登录状态超时，请重新运行同步工具。"
    try:
        # 作品管理页会先加载，再根据此请求的结果把未登录用户跳转到登录页。
        with page.expect_response(
            lambda response: response.request.method == "GET"
            and response.url.partition("?")[0].rstrip("/") == WRITER_USER_INFO_URL,
            timeout=30_000,
        ) as account_info:
            page.goto(WRITER_BOOKS_URL, wait_until="commit", timeout=25_000)
        response = account_info.value
        if not response.ok:
            raise SyncError(f"番茄后台登录检查失败（HTTP {response.status}）。")
        payload = response.json()
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise SyncError("番茄后台返回了无法识别的登录状态。")
        if payload["code"] == 0:
            print("已检测到有效的番茄作家后台登录态。", flush=True)
            return

        page.get_by_text("扫码登录", exact=True).first.wait_for(timeout=20_000)
        page.bring_to_front()
        print("请在打开的番茄登录页完成登录，成功后会自动继续。", flush=True)
        if page.is_closed():
            raise SyncError("登录窗口已关闭。")
        timeout_message = "等待番茄登录超时，请重新运行同步工具。"
        page.wait_for_url(is_writer_route, wait_until="domcontentloaded", timeout=300_000)
    except PlaywrightError as exc:
        if page.is_closed():
            raise SyncError("登录窗口已关闭。") from exc
        if isinstance(exc, PlaywrightTimeoutError):
            raise SyncError(timeout_message) from exc
        raise SyncError(f"等待番茄登录时发生错误：{exc}") from exc
    print("已登录番茄作家后台。")


def command_login(args: argparse.Namespace, config: dict[str, Any]) -> int:
    with browser_session(config, force_headed=True) as (_, page):
        ensure_writer_login(page)
    return 0


def command_check(args: argparse.Namespace, config: dict[str, Any]) -> int:
    with browser_session(config) as (_, page):
        goto_page(page, manage_url(config))
        if not is_logged_in(page):
            raise SyncError("请先运行 login，登录后重新检查书号。")
        url = urllib.parse.urlsplit(page.url)
        wanted = f"/main/writer/chapter-manage/{config['book_id']}"
        if urllib.parse.unquote(url.path).split("&", 1)[0].rstrip("/") != wanted:
            raise SyncError("浏览器没有进入该书号的章节管理页。")
        labels = page.locator("body").inner_text(timeout=10_000)
        if "章节" not in labels or config["book_name"] not in labels:
            raise SyncError("章节管理页未显示配置的作品名。请核对书号、书名及账号权限。")
        print(f"已打开《{config['book_name']}》的章节管理页。")
    return 0


def editor_item_id(page: Any, config: dict[str, Any]) -> str:
    assert_book_editor_url(page.url, config)
    item_id = urllib.parse.urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1]
    if not item_id.isdigit():
        raise SyncError("番茄编辑器没有返回可识别的章节 ID。")
    return item_id


def matching_server_editor(
    page: Any, config: dict[str, Any], chapter: Chapter, row: dict[str, Any], page_type: str
) -> tuple[Any, bool]:
    editor = open_existing_editor(page, config, chapter, page_type, restore_draft=False)
    if editor_item_id(editor, config) != str(row.get("item_id")):
        raise SyncError(f"第{chapter.number}章编辑器 ID 和后台目录不一致。")
    title, body, serial = read_open_editor(editor)
    known_empty_draft = page_type == "2" and row.get("word_number") == 0
    if not title or (not body and not known_empty_draft) or serial != str(chapter.number):
        raise SyncError(f"第{chapter.number}章的服务器编辑器没有返回完整的章号、标题和正文。")
    return editor, title == chapter.title and body == platform_body(chapter.body)


def choose_ai_declaration(args: argparse.Namespace, config: dict[str, Any]) -> None:
    declaration = args.ai_declaration or config.get("ai_declaration")
    if declaration not in ("yes", "no"):
        try:
            answer = input("提交修订前请选择 AI 创作声明，输入 y 表示是，n 表示否。 ")
        except EOFError as exc:
            raise SyncError("需要作者选择本次修订的 AI 创作声明。") from exc
        declaration = {"y": "yes", "n": "no", "是": "yes", "否": "no"}.get(answer.strip().lower())
    if declaration not in ("yes", "no"):
        raise SyncError("未选择有效的 AI 创作声明。")
    config["ai_declaration"] = declaration


def command_sync(args: argparse.Namespace, config: dict[str, Any]) -> int:
    root, current, changes = calculate_changes(config)
    deleted = [change.number for change in changes if change.kind == "deleted"]
    if deleted:
        raise SyncError(f"本地缺少已记录的第{chapter_ranges(deleted)}章，请先核对删章或重编号。")
    changed = {change.number for change in changes}
    state = load_state(config)
    with browser_session(config, force_headed=True) as (_, page):
        from playwright.sync_api import Error as PlaywrightError

        ensure_writer_login(page)
        print("正在读取番茄章节列表和草稿箱。", flush=True)
        try:
            published = index_catalog(read_published_catalog(page, config), "章节列表")
            draft_rows = read_draft_catalog(page, config)
            drafts = index_catalog(draft_rows, "草稿箱")
            revisions = [current[n] for n in sorted(changed & published.keys())]
            draft_work = [
                current[n] for n in sorted(current.keys() - published.keys())
                if n in changed or n not in drafts
            ]
            draft_ids = {str(row.get("item_id")) for row in draft_rows}
            creation_url = new_draft_url(page, config) if any(c.number not in drafts for c in draft_work) else None
            pending = state.get("pending_draft") or {}
            print(
                f"本地 {len(current)} 章，番茄章节列表 {len(published)} 章，草稿箱 {len(draft_rows)} 条。"
                f"本次核对已提交章节 {len(revisions)} 章，处理草稿 {len(draft_work)} 章。",
                flush=True,
            )

            checked = submitted = saved = 0
            revision_error = None
            for chapter in revisions:
                number = chapter.number
                try:
                    page, identical = matching_server_editor(page, config, chapter, published[number], "1")
                    if identical:
                        receipt = f"第{number}章已与番茄服务器内容逐字核对"
                        checked += 1
                    else:
                        if published[number].get("display_status") != 1:
                            raise SyncError(f"第{number}章当前处于审核或其他不可确认的状态。")
                        choose_ai_declaration(args, config)
                        print(f"第{number}章有修订，正在提交番茄审核。", flush=True)
                        fill_with_recovery(page, chapter, False)
                        receipt = submit_and_verify(
                            page, config, chapter, capture_evidence=False,
                            previous_title=published[number].get("title"),
                        )
                        if "修改审核中" not in receipt:
                            page, exact = matching_server_editor(page, config, chapter, published[number], "1")
                            if not exact:
                                raise SyncError(f"第{number}章提交后的服务器正文或标题不一致。")
                        submitted += 1
                    mark_success(config, state, root, chapter, receipt, "published")
                    print(f"第{number}章{'内容一致' if identical else '修订已提交并核对状态'}。", flush=True)
                except (SyncError, PlaywrightError) as exc:
                    revision_error = f"第{number}章的修订流程中断：{exc}"
                    print(revision_error, flush=True)
                    break

            for index, chapter in enumerate(draft_work, 1):
                number = chapter.number
                print(f"[{index}/{len(draft_work)}] 同步第{number}章草稿。", flush=True)
                if number in drafts:
                    page, identical = matching_server_editor(page, config, chapter, drafts[number], "2")
                elif pending.get("number") == number and pending.get("item_id") in draft_ids:
                    draft_id = pending["item_id"]
                    if not draft_id.isdigit() or any(str(row.get("item_id")) == draft_id for row in drafts.values()):
                        raise SyncError(f"第{number}章的待续跑草稿与后台编号冲突。")
                    address = f"{WRITER_ORIGIN}/main/writer/{config['book_id']}/publish/{draft_id}?enter_from=modifydraft"
                    goto_page(page, address)
                    if editor_item_id(page, config) != draft_id:
                        raise SyncError(f"第{number}章的待续跑草稿打开后 ID 不一致。")
                    identical = False
                else:
                    assert creation_url is not None
                    page = open_new_draft_editor(page, config, chapter, creation_url)
                    draft_id = editor_item_id(page, config)
                    if draft_id in draft_ids:
                        raise SyncError(f"第{number}章的新建入口返回了已有草稿 ID。")
                    draft_ids.add(draft_id)
                    pending = {"number": number, "item_id": draft_id}
                    state["pending_draft"] = pending
                    save_json(config["state_file"], state)
                    identical = False
                if identical:
                    receipt = f"第{number}章草稿已与番茄服务器内容逐字核对"
                    checked += 1
                else:
                    fill_with_recovery(page, chapter, True)
                    save_draft(page, chapter)
                    receipt = verify_draft_exact(page, config, chapter)
                    saved += 1
                if pending.get("number") == number:
                    state.pop("pending_draft", None)
                    pending = {}
                mark_success(config, state, root, chapter, receipt, "draft")
                print(f"第{number}章草稿{'内容一致' if identical else '已保存并回读'}。", flush=True)

            print(f"本次草稿保存 {saved} 章，修订提交 {submitted} 章，内容一致 {checked} 章。", flush=True)
            if revision_error:
                raise SyncError(revision_error)
        except PlaywrightError as exc:
            raise SyncError(f"番茄页面交互中断：{exc}") from exc

    if not calculate_changes(config)[2]:
        mark_successful_commit(config, state, root)
    return 0


def selected_actionable_changes(
    args: argparse.Namespace, config: dict[str, Any]
) -> tuple[Path, list[Change]]:
    root, _, changes = calculate_changes(
        config, include_all=bool(getattr(args, "force_current", False))
    )
    chapters_arg = getattr(args, "chapters", None)
    from_chapter = getattr(args, "from_chapter", None)
    if chapters_arg and from_chapter is not None:
        raise SyncError("--chapters 和 --from-chapter 不能同时使用。")
    if from_chapter is not None:
        if from_chapter <= 0:
            raise SyncError("--from-chapter 必须大于 0。")
        ignored_deleted = [
            change.number
            for change in changes
            if change.number >= from_chapter and change.kind == "deleted"
        ]
        changes = [
            change
            for change in changes
            if change.number >= from_chapter and change.chapter is not None
        ]
        if ignored_deleted:
            print(
                "按起始章同步时已忽略本地不存在的章节："
                + ", ".join(map(str, ignored_deleted))
                + "；不会删除番茄后台内容。"
            )
    else:
        changes = filter_changes(changes, parse_chapter_selection(chapters_arg))
    deleted = [change for change in changes if change.kind == "deleted"]
    if deleted:
        numbers = ", ".join(str(change.number) for change in deleted)
        raise SyncError(f"检测到删除或重编号章节：{numbers}；拒绝自动操作后台。")
    if not changes:
        raise SyncError("没有可同步的章节。")
    return root, changes


def command_adopt(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """核对作者手动上传的章节，并把完全一致的远端版本写入同步状态。"""
    root, changes = selected_actionable_changes(args, config)
    state = load_state(config)
    print_plan(changes)
    with browser_session(config) as (_, page):
        for index, change in enumerate(changes, start=1):
            chapter = change.chapter
            assert chapter is not None
            print(
                f"\n[{index}/{len(changes)}] 核对手动同步的第{chapter.number}章"
                f"《{chapter.title}》"
            )
            try:
                editor = open_existing_editor(page, config, chapter, "1")
            except ChapterNotFound:
                row_text = verify_draft_exact(page, config, chapter)
                remote_target = "draft"
            else:
                page = editor
                verify_open_editor_exact(editor, config, chapter, "已发布章节")
                _, row_text = find_chapter_row(
                    editor,
                    config,
                    chapter.number,
                    "1",
                    announce_cache_hits=False,
                )
                remote_target = "published"
            mark_success(config, state, root, chapter, row_text, remote_target)
            print(
                f"第{chapter.number}章远端标题和正文完全一致，"
                f"已认领为手动同步（{remote_target}）。"
            )

    _, _, remaining = calculate_changes(config, include_all=False)
    if not remaining:
        mark_successful_commit(config, state, root)
    print("\n认领完成；以上章节以后不会重复同步，除非本地正文再次发生变化。")
    return 0


def command_skip(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """由作者明确确认后，把本地当前版本记为已处理，不读取或修改远端。"""
    if not args.accept_current:
        raise SyncError("skip 必须显式传入 --accept-current。")
    selection = parse_chapter_selection(args.chapters)
    if not selection:
        raise SyncError("skip 必须用 --chapters 指定至少一章。")
    root, current, _ = current_and_baseline(config)
    missing = sorted(selection - set(current))
    if missing:
        raise SyncError("本地正文没有这些章节：" + ", ".join(map(str, missing)))
    state = load_state(config)
    for number in sorted(selection):
        chapter = current[number]
        state.setdefault("ignored_deleted_chapters", {}).pop(str(number), None)
        state["chapters"][str(number)] = {
            "title": chapter.title,
            "hash": chapter.digest,
            "characters": len(chapter.body),
            "volume": None,
            "verified_at": None,
            "accepted_at": now_iso(),
            "git_commit": git_commit(root),
            "remote_row_text": "author accepted manual sync without remote verification",
            "remote_target": "manual",
        }
        print(f"第{number}章已按作者确认标记为手动处理，后续同步将跳过。")
    state["updated_at"] = now_iso()
    save_json(config["state_file"], state)

    _, _, remaining = calculate_changes(config, include_all=False)
    if not remaining:
        mark_successful_commit(config, state, root)
    print("本地正文再次修改后，该章会重新进入待同步计划。")
    return 0


def command_accept_deleted(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """确认本地删章并停止阻塞同步；不会删除番茄后台内容。"""
    if not args.keep_remote:
        raise SyncError("accept-deleted 必须显式传入 --keep-remote。")
    selection = parse_chapter_selection(args.chapters)
    if not selection:
        raise SyncError("accept-deleted 必须用 --chapters 指定至少一章。")
    root, current, baseline = current_and_baseline(config)
    still_exists = sorted(selection & set(current))
    if still_exists:
        raise SyncError(
            "这些章节仍存在于本地正文，不能确认删除："
            + ", ".join(map(str, still_exists))
        )
    state = load_state(config)
    ignored = state.setdefault("ignored_deleted_chapters", {})
    for number in sorted(selection):
        old = state["chapters"].pop(str(number), None)
        previous = baseline.get(number)
        ignored[str(number)] = {
            "title": (old or {}).get("title")
            or (previous.title if previous else "未知标题"),
            "hash": (old or {}).get("hash")
            or (previous.digest if previous else None),
            "accepted_at": now_iso(),
            "git_commit": git_commit(root),
            "remote_action": "kept untouched",
        }
        print(
            f"第{number}章已确认从本地删除；以后不会阻止一键同步，"
            "番茄后台内容保持不变。"
        )
    state["updated_at"] = now_iso()
    save_json(config["state_file"], state)
    print("如果以后重新写入同章号，它会作为新增章节重新进入同步计划。")
    return 0


def command_fill(args: argparse.Namespace, config: dict[str, Any]) -> int:
    _, changes = selected_actionable_changes(args, config)
    if len(changes) != 1:
        raise SyncError("fill 每次只允许一章，请用 --chapters 指定单章。")
    change = changes[0]
    chapter = change.chapter
    assert chapter is not None
    # 未要求立即关闭时，fill 命令需要让作者看到页面并人工检查。
    with browser_session(config, force_headed=not args.close_immediately) as (_, page):
        editor_page, is_new, _ = open_editor_for_change(
            page,
            config,
            change,
            bool(args.allow_create_missing or config.get("create_missing_chapters")),
            bool(
                args.missing_to_draft
                or (
                    config.get("missing_chapters_to_draft")
                    and not args.allow_create_missing
                )
            ),
        )
        fill_with_recovery(editor_page, chapter, is_new)
        shot = screenshot(editor_page, config, chapter, "fill_only")
        print(f"第{chapter.number}章已填写并通过回读校验，未点击“下一步”：{shot}")
        if not args.close_immediately:
            input("请人工检查浏览器；检查完成后按 Enter 关闭专用浏览器……")
    return 0


def command_draft(args: argparse.Namespace, config: dict[str, Any]) -> int:
    root, changes = selected_actionable_changes(args, config)
    if len(changes) != 1:
        raise SyncError("draft 每次只允许一章，请用 --chapters 指定单章。")
    change = changes[0]
    chapter = change.chapter
    assert chapter is not None
    with browser_session(config) as (_, page):
        editor_page = open_draft_editor(page, config, chapter, args.reuse_blank)
        fill_with_recovery(editor_page, chapter, True)
        editor_shot = screenshot(editor_page, config, chapter, "draft_filled")
        save_draft(editor_page, chapter)
        row_text = verify_draft_exact(editor_page, config, chapter)
        mark_success(config, load_state(config), root, chapter, row_text, "draft")
        verification_shot = screenshot(editor_page, config, chapter, "draft_verified")
        print(f"第{chapter.number}章已保存到草稿箱并验证：{row_text}")
        print(f"编辑器截图：{editor_shot}")
        print(f"服务器回读截图：{verification_shot}")
    return 0


def command_verify_draft(args: argparse.Namespace, config: dict[str, Any]) -> int:
    selection = parse_chapter_selection(args.chapters)
    if not selection or len(selection) != 1:
        raise SyncError("verify-draft 每次只允许指定一章。")
    number = next(iter(selection))
    chapters = read_manuscript(config["manuscript"])
    if number not in chapters:
        raise SyncError(f"本地正文没有第{number}章。")
    chapter = chapters[number]
    with browser_session(config) as (_, page):
        row, row_text = find_chapter_row(page, config, number, "2")
        box_shot = config["artifact_dir"] / f"chapter_{number}_draft_box.png"
        box_shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(box_shot), full_page=True)
        verified_row_text = verify_draft_exact(page, config, chapter)
        print(f"草稿箱记录：{row_text}")
        print(f"章节号：{chapter.number}")
        print(f"标题：{chapter.title}")
        print(f"正文校验：一致（上传文本 {len(platform_body(chapter.body))} 字符）")
        print(f"草稿箱截图：{box_shot}")
        if verified_row_text != row_text:
            print(f"复查时草稿箱记录已更新：{verified_row_text}")
    return 0


def command_apply(args: argparse.Namespace, config: dict[str, Any]) -> int:
    if not args.confirm_publish:
        raise SyncError("真实提交必须显式传入 --confirm-publish。")
    if config.get("ai_declaration") not in ("yes", "no"):
        raise SyncError(
            "apply 前必须在配置中将 ai_declaration 明确设为 yes 或 no，脚本不会替作者猜测。"
        )
    try:
        root, changes = selected_actionable_changes(args, config)
    except SyncError as exc:
        if args.no_change_ok and str(exc) == "没有可同步的章节。":
            print("没有检测到需要同步的章节。")
            return 0
        raise
    limit = int(config["max_apply_chapters"])
    if len(changes) > limit and not args.allow_many:
        raise SyncError(
            f"本次有 {len(changes)} 章，超过安全上限 {limit}；复核后可传 --allow-many。"
        )
    state = load_state(config)
    skipped_missing: list[int] = []
    config["_published_lookup_cache_enabled"] = len(changes) > 1
    if len(changes) == 1:
        config.pop("_published_page_index", None)
        config.pop("_published_chapter_locations", None)
        print("单章同步：直接查找章节。")
    print_plan(changes)
    with browser_session(config) as (_, page):
        for index, change in enumerate(changes, start=1):
            chapter = change.chapter
            assert chapter is not None
            volume = volume_for_chapter(config, chapter.number)
            volume_label = f"（{volume}）" if volume else ""
            print(
                f"\n[{index}/{len(changes)}] 处理第{chapter.number}章"
                f"《{chapter.title}》{volume_label}"
            )
            try:
                editor_page, is_new, remote_target = open_editor_for_change(
                    page,
                    config,
                    change,
                    bool(args.allow_create_missing or config.get("create_missing_chapters")),
                    bool(
                        args.missing_to_draft
                        or (
                            config.get("missing_chapters_to_draft")
                            and not args.allow_create_missing
                        )
                    ),
                )
            except RemoteChapterMissing:
                if not args.skip_missing:
                    raise
                skipped_missing.append(chapter.number)
                print(f"第{chapter.number}章远端不存在，已跳过；没有创建或发布。")
                continue
            fill_with_recovery(editor_page, chapter, is_new)
            screenshot(editor_page, config, chapter, "filled")
            if remote_target == "draft":
                save_draft(editor_page, chapter)
                row_text = verify_draft_exact(editor_page, config, chapter)
                screenshot(editor_page, config, chapter, "draft_verified")
                mark_success(config, state, root, chapter, row_text, "draft")
                print(f"第{chapter.number}章尚未发布，已同步到草稿箱并验证：{row_text}")
            else:
                row_text = submit_and_verify(
                    editor_page,
                    config,
                    chapter,
                    new_published=is_new,
                )
                mark_success(config, state, root, chapter, row_text, "published")
                print(f"第{chapter.number}章已提交并核对列表状态：{row_text}")
            page = editor_page
            if index < len(changes):
                time.sleep(1)
    if skipped_missing:
        print("已跳过远端缺失章节：" + ", ".join(map(str, skipped_missing)))
        print("因存在未同步章节，本次不会推进完整同步 commit 基线。")
    elif not calculate_changes(config)[2]:
        mark_successful_commit(config, state, root)
    return 0


def command_install_hook(args: argparse.Namespace, config: dict[str, Any]) -> int:
    if not args.confirm_publish:
        raise SyncError("启用提交后自动同步必须显式传入 --confirm-publish。")
    if config.get("ai_declaration") not in ("yes", "no"):
        raise SyncError("安装自动提交 hook 前，必须先配置 ai_declaration=yes 或 no。")
    root, _, _ = current_and_baseline(config)
    hook = root / run_git(["rev-parse", "--git-path", "hooks/post-commit"], root).stdout.strip()
    marker = "# fanqie-sync-hook"
    if hook.exists() and marker not in hook.read_text(encoding="utf-8", errors="replace"):
        raise SyncError(f"已有非本工具的 post-commit hook，拒绝覆盖：{hook}")
    python = shlex.quote(Path(sys.executable).as_posix())
    script = shlex.quote(Path(__file__).resolve().as_posix())
    settings = shlex.quote(config["_config_path"].as_posix())
    log = config["state_file"].parent / "hook.log"
    logs_dir = shlex.quote(log.parent.as_posix())
    log_path = shlex.quote(log.as_posix())
    hook_content = f"""#!/bin/sh
{marker}
mkdir -p {logs_dir}
{python} {script} --config {settings} hook-sync >> {log_path} 2>&1
exit 0
"""
    state = load_state(config)
    state["hook_installed_at"] = now_iso()
    save_json(config["state_file"], state)
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(hook_content, encoding="utf-8", newline="\n")
    if os.name != "nt":
        hook.chmod(hook.stat().st_mode | 0o100)
    print(f"已安装自动同步 hook：{hook}")
    print("以后每次提交后会自动运行 hook-sync；失败记录写入 .fanqie-sync/hook.log。")
    return 0


def command_hook_sync(args: argparse.Namespace, config: dict[str, Any]) -> int:
    if not load_state(config).get("hook_installed_at"):
        raise SyncError("请先使用 install-hook 明确启用自动同步。")
    if config.get("ai_declaration") not in ("yes", "no"):
        raise SyncError("hook-sync 需要 ai_declaration=yes 或 no。")
    root, _, changes = calculate_changes(config, include_all=False)
    deleted = [change for change in changes if change.kind == "deleted"]
    if deleted:
        numbers = ", ".join(str(change.number) for change in deleted)
        raise SyncError(f"自动同步检测到删除/重编号章节：{numbers}；已停止。")
    if not changes:
        state = load_state(config)
        mark_successful_commit(config, state, root)
        print("本次提交没有正文章节变化。")
        return 0
    namespace = argparse.Namespace(
        chapters=None,
        confirm_publish=True,
        allow_many=False,
        allow_create_missing=bool(config.get("create_missing_chapters")),
        force_current=False,
        skip_missing=False,
        no_change_ok=True,
        missing_to_draft=bool(config.get("missing_chapters_to_draft", True)),
    )
    return command_apply(namespace, config)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="将 Git/哈希检测到的章节变化同步到番茄作家后台。")
    parser.add_argument(
        "--config", type=Path, help="逐书配置路径，默认从当前目录向上查找"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan = subparsers.add_parser("plan", help="只计算并输出同步计划，不访问番茄")
    plan.add_argument("--chapters", help="仅选择章节，例如 1,3,5-8")
    plan.add_argument("--all", action="store_true", help="把当前所有章节列入计划")
    plan.add_argument("--no-write", action="store_true", help="仅输出，不保存计划文件")

    baseline = subparsers.add_parser("baseline", help="将当前正文标记成本地同步基线，不访问番茄")
    baseline.add_argument("--accept-current", action="store_true", help="确认把当前所有章节写入状态")

    subparsers.add_parser("login", help="打开专用浏览器，人工登录并保存会话")
    subparsers.add_parser("check", help="只读核对配置书号的章节管理页")
    sync = subparsers.add_parser("sync", help="登录后保存缺失章节为草稿，并提交已有章节的修订")
    sync.add_argument("--ai-declaration", choices=("yes", "no"), help="本次提交修订使用的 AI 创作声明")

    adopt = subparsers.add_parser(
        "adopt", help="核对并认领作者已手动同步的章节，不修改番茄后台"
    )
    adopt.add_argument("--chapters", required=True, help="指定章节，例如 59,60-62")

    skip = subparsers.add_parser(
        "skip", help="信任作者的手动处理结果，把本地当前版本标为已同步"
    )
    skip.add_argument("--chapters", required=True, help="指定章节，例如 59,60-62")
    skip.add_argument(
        "--accept-current",
        action="store_true",
        help="确认不校验远端，直接接受本地当前版本为同步基线",
    )

    accept_deleted = subparsers.add_parser(
        "accept-deleted", help="确认本地删章，不再阻止同步；远端保持不变"
    )
    accept_deleted.add_argument("--chapters", required=True, help="指定已删除章节，例如 70")
    accept_deleted.add_argument(
        "--keep-remote",
        action="store_true",
        help="确认脚本不删除番茄后台对应章节或草稿",
    )

    fill = subparsers.add_parser("fill", help="只填写一章并回读校验，不进入提交链路")
    fill.add_argument("--chapters", help="必须最终只选中一章，例如 12")
    fill.add_argument("--close-immediately", action="store_true", help="填充后立即关闭浏览器")
    fill.add_argument(
        "--force-current",
        action="store_true",
        help="即使相对同步基线未变化，也强制使用当前本地章节",
    )
    fill.add_argument(
        "--allow-create-missing",
        action="store_true",
        help="远端和草稿均不存在时，允许按新章节打开编辑器",
    )
    fill.add_argument(
        "--missing-to-draft",
        action="store_true",
        help="未发布章节写入草稿箱；同章草稿存在时覆盖",
    )

    draft = subparsers.add_parser("draft", help="把一章写入草稿箱并回到列表验证，不发布")
    draft.add_argument("--chapters", required=True, help="只允许指定一章，例如 58")
    draft.add_argument(
        "--reuse-blank",
        action="store_true",
        help="优先复用草稿箱中的一篇“未命名草稿”",
    )

    verify_draft = subparsers.add_parser(
        "verify-draft", help="只读回读草稿标题和正文，与本地章节逐字比较"
    )
    verify_draft.add_argument("--chapters", required=True, help="只允许指定一章，例如 58")

    apply = subparsers.add_parser("apply", help="提交所有选中变更并回到管理页验证")
    apply.add_argument("--chapters", help="仅选择章节，例如 1,3,5-8")
    apply.add_argument(
        "--from-chapter",
        type=int,
        help="只同步当前正文中从该章起实际存在的变更，忽略缺失章且不删除远端",
    )
    apply.add_argument("--confirm-publish", action="store_true", help="明确授权点击确认发布")
    apply.add_argument("--allow-many", action="store_true", help="允许超过配置中的单次章节上限")
    apply.add_argument(
        "--force-current",
        action="store_true",
        help="即使相对同步基线未变化，也强制覆盖指定远端章节",
    )
    apply.add_argument(
        "--allow-create-missing",
        action="store_true",
        help="远端和草稿均不存在时，允许按新章节创建并提交",
    )
    apply.add_argument(
        "--missing-to-draft",
        action="store_true",
        help="未发布章节写入草稿箱；同章草稿存在时覆盖，不发布",
    )
    apply.add_argument(
        "--skip-missing",
        action="store_true",
        help="远端和草稿均不存在时跳过，不创建、不发布",
    )
    apply.add_argument(
        "--no-change-ok",
        action="store_true",
        help="没有变更时以成功状态退出，适合双击脚本",
    )

    hook = subparsers.add_parser("install-hook", help="安装可选的 Git post-commit 自动同步 hook")
    hook.add_argument("--confirm-publish", action="store_true", help="允许此后的 Git 提交触发同步")
    subparsers.add_parser("hook-sync", help="供 post-commit hook 调用的内部同步入口")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config or find_config())
        if args.command not in ("plan", "login") and not config["book_id"]:
            raise SyncError("请先填写本书配置中的 book_id。plan 和 login 可在绑定前使用。")
        commands = {
            "plan": command_plan,
            "baseline": command_baseline,
            "login": command_login,
            "check": command_check,
            "sync": command_sync,
            "adopt": command_adopt,
            "skip": command_skip,
            "accept-deleted": command_accept_deleted,
            "fill": command_fill,
            "draft": command_draft,
            "verify-draft": command_verify_draft,
            "apply": command_apply,
            "install-hook": command_install_hook,
            "hook-sync": command_hook_sync,
        }
        command = commands[args.command]
        if args.command == "plan" and args.no_write:
            return command(args, config)
        with exclusive_lock(config["state_file"].parent / "sync.lock"):
            return command(args, config)
    except (SyncError, TypeError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
