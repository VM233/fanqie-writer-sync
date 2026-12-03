"""Use the writer editor's visible controls and verify the resulting replies."""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import Any, Callable
from uuid import uuid4

import fanqie_sync as sync


AUDIT_PATH = "/app/book/pre_audit_article/v0"
DELETE_PATH = "/api/author/delete_article/v1"
AUDIT_CONFIRM = "是否进行内容风险检测？"
DELETE_CONFIRM = "确定删除该草稿内容？"
TEMP_TITLE = re.compile(r"稿件检测临时[0-9a-f]{12}")
EMPTY_DRAFT_TITLE = "未命名草稿"
CHAPTER_QUOTA = re.compile(
    r"本章节[^\r\n]{0,42}(?:剩余(?:使用)?次数\s*(?:为|：|:)?\s*0\s*次|"
    r"(?:检测|使用)次数[^\r\n]{0,10}(?:用完|耗尽|达上限))"
)


class ChapterScanError(sync.SyncError):
    """The current chapter remains pending while other chapters can proceed."""


class ChapterQuotaExhausted(ChapterScanError):
    """The editor explicitly reports a chapter-specific limit."""


class PublishedRiskUnavailable(ChapterScanError):
    """This published editor exposes only the spelling checker."""


def writer_post(response: Any, path: str) -> bool:
    address = urllib.parse.urlsplit(response.url)
    return (address.scheme, address.hostname, address.path.rstrip("/"), response.request.method) == (
        "https", "fanqienovel.com", path, "POST"
    )


def read_reply(response: Any, label: str) -> dict[str, Any]:
    if not response.ok:
        raise sync.SyncError(f"番茄{label}失败（HTTP {response.status}）。")
    payload = response.json()
    if not isinstance(payload, dict) or type(payload.get("code")) is not int:
        raise sync.SyncError(f"番茄{label}返回了无法确认的结果。")
    if payload["code"] != 0:
        message = str(payload.get("message", "")).splitlines()
        if label == "稿件检测" and any(CHAPTER_QUOTA.search(line) for line in message):
            raise ChapterQuotaExhausted("本章风险检测次数已用完。")
        raise sync.SyncError(f"番茄{label}未成功（{payload['code']} {message[0][:180] if message else ''}）。")
    return payload


def decode_audit(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data") if payload.get("code") == 0 else None
    result = data.get("pre_audit_result") if isinstance(data, dict) else None
    raw = result.get("risk_texts") if isinstance(result, dict) else None
    if (not isinstance(raw, list) or type(result.get("doc_version")) is not int
            or type(result.get("order")) is not int):
        raise sync.SyncError("番茄没有返回一份完整的风险检测结果。")
    hits = []
    for item in raw:
        reasons = item.get("reasons") if isinstance(item, dict) else None
        snippet = item.get("text") if isinstance(item, dict) else None
        if (not isinstance(reasons, list) or not reasons or
                any(not isinstance(reason, str) or not reason.strip() for reason in reasons)
                or not isinstance(snippet, str) or not snippet.strip()):
            raise sync.SyncError("番茄风险条目缺少类型或提示片段。")
        hits.append({"risk": "、".join(reasons), "reasons": reasons, "snippet": snippet})
    return {"risk_count": len(raw), "hits": hits, "doc_version": result["doc_version"],
            "audit_order": result["order"]}


def find_confirm_dialog(page: Any, title: str) -> Any:
    page.get_by_text(title, exact=True).first.wait_for(state="visible", timeout=10_000)
    matching = [dialog for dialog in sync.visible_dialogs(page)
                if dialog.get_by_text(title, exact=True).count() == 1]
    if len(matching) != 1:
        raise sync.SyncError(f"无法确认番茄的操作弹窗「{title}」。")
    return matching[0]


def open_risk_panel(page: Any) -> Any:
    panel = page.locator(".serial-ai-item-typo.serial-ai-item-active")
    menu = page.locator(".serial-ai-nav-item-title")
    risk = menu.filter(has_text=re.compile(r"^风险提示$"))
    source = urllib.parse.parse_qs(urllib.parse.urlsplit(page.url).query)
    if ("modifychapter" in source.get("enter_from", [])
            and menu.filter(has_text=re.compile(r"^错别字$")).first.is_visible()
            and not risk.first.is_visible()
            and not panel.locator(".typo-title-review").first.is_visible()):
        raise PublishedRiskUnavailable("已发布编辑页仅提供智能纠错。")
    if not panel.is_visible():
        risk.click(timeout=10_000)
    panel.locator(".typo-title-review").click(timeout=10_000)
    return panel


def detect_in_editor(page: Any, config: dict[str, Any], expected: sync.Chapter) -> dict[str, Any]:
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    item_id = sync.editor_item_id(page, config)
    body = sync.platform_body(expected.body)
    if sync.read_open_editor(page)[:2] != (expected.title, body):
        raise ChapterScanError("检测前回读的章名或正文与本地版本不一致。")
    panel = open_risk_panel(page)
    action = panel.get_by_text("开启检测", exact=True)
    exhausted = panel.get_by_text(CHAPTER_QUOTA).first
    try:
        exhausted.or_(action).first.wait_for(state="visible", timeout=10_000)
    except PlaywrightTimeout as exc:
        raise sync.SyncError("番茄风险提示面板未显示检测入口或本章次数。") from exc
    if exhausted.is_visible():
        raise ChapterQuotaExhausted("本章风险检测次数已用完。")
    if action.count() != 1:
        raise sync.SyncError("番茄风险提示面板出现了多个检测入口。")
    action.click(timeout=10_000)
    dialog = find_confirm_dialog(page, AUDIT_CONFIRM)
    with page.expect_response(lambda response: writer_post(response, AUDIT_PATH), timeout=40_000) as completed:
        dialog.get_by_role("button", name="确定", exact=True).click(timeout=10_000)
    response = completed.value
    request = response.request.post_data_json
    if not isinstance(request, dict) or request.get("item_id") != item_id or not isinstance(request.get("content"), str):
        raise sync.SyncError("检测请求没有对应本次打开的章节和正文。")
    sent = page.evaluate(
        r"""value => Array.from(new DOMParser().parseFromString(value, 'text/html')
            .querySelectorAll('p'), paragraph => paragraph.textContent || '').join('\n')""",
        request["content"],
    )
    if sync.platform_body(sent) != body or sync.editor_item_id(page, config) != item_id:
        raise sync.SyncError("番茄检测使用的正文或章节 ID 与本次选择不一致。")
    if sync.read_open_editor(page)[:2] != (expected.title, body):
        raise ChapterScanError("检测期间的编辑器内容发生变化，章节需要复检。")
    return decode_audit(read_reply(response, "稿件检测"))


def draft_item_id(row: dict[str, Any]) -> str:
    item_id = str(row.get("item_id", ""))
    if not re.fullmatch(r"[0-9]+", item_id):
        raise sync.SyncError("番茄草稿目录缺少可识别的 ID。")
    return item_id


def draft_display_title(title: str) -> str:
    return f"第 章 {title}"


def make_temp_chapter(chapter: sync.Chapter) -> sync.Chapter:
    title = "稿件检测临时" + uuid4().hex[:12]
    return replace(chapter, title=title, digest=sync.chapter_digest(title, chapter.body))


@dataclass
class RiskCatalog:
    rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    known_ids: set[str] = field(default_factory=set)
    lock: Any = field(default_factory=Lock)

    def claim_new_draft(self, item_id: str) -> bool:
        with self.lock:
            if item_id in self.known_ids:
                return False
            self.known_ids.add(item_id)
            return True


class RiskBrowser:
    def __init__(self, page: Any, config: dict[str, Any], state: dict[str, Any],
                 checkpoint: Callable[[], None], catalog: RiskCatalog | None = None):
        self.page = page
        self.config = config
        self.state = state
        self.checkpoint = checkpoint
        self.catalog = catalog if catalog is not None else RiskCatalog()

    def load_catalogs(self) -> None:
        rows = {
            "1": sync.read_published_catalog(self.page, self.config),
            "2": sync.read_draft_catalog(self.page, self.config),
        }
        ids = {str(row.get("item_id")) for page_rows in rows.values() for row in page_rows}
        self.catalog = RiskCatalog(rows, ids)

    def check(self, chapter: sync.Chapter) -> dict[str, Any]:
        reason = "待检版本与可用的后台章节不同"
        for page_type, source in (("1", "正式章节"), ("2", "已有草稿")):
            if not self.open_matching_editor(chapter, page_type):
                continue
            try:
                return {**detect_in_editor(self.page, self.config, chapter), "via": source}
            except ChapterQuotaExhausted:
                reason = "匹配的后台章节检测次数已用完"
            except PublishedRiskUnavailable:
                reason = "已发布编辑页仅提供智能纠错"

        temporary = self.open_temporary_editor(chapter)
        try:
            return {**detect_in_editor(self.page, self.config, temporary), "via": f"临时草稿（{reason}）"}
        except ChapterQuotaExhausted as exc:
            raise sync.SyncError("新建临时稿也没有可用的检测次数，本次批量检测暂停。") from exc

    def open_matching_editor(self, chapter: sync.Chapter, page_type: str) -> bool:
        candidates = [row for row in self.catalog.rows[page_type]
                      if sync.chapter_number_from_catalog(row) == chapter.number]
        if len(candidates) != 1:
            return False
        item_id = draft_item_id(candidates[0])
        if page_type == "2":
            sync.open_existing_editor(
                self.page, self.config, chapter, page_type, restore_draft=False, expected_item_id=item_id,
            )
        else:
            try:
                row, description = sync.find_chapter_row(self.page, self.config, chapter.number, page_type)
            except sync.ChapterNotFound:
                return False
            if re.search(r"不可编辑|禁止修改", description):
                return False
            link = sync.visible_locator(row.locator(f'a[href*="/publish/{item_id}/"]'))
            if link is None:
                return False
            address = urllib.parse.urljoin(self.page.url, link.get_attribute("href") or "")
            sync.assert_book_editor_url(address, self.config)
            sync.goto_page(self.page, address)
            if sync.editor_item_id(self.page, self.config) != item_id:
                raise sync.SyncError("编辑器打开了与所选目录项不同的章节。")
            sync.dismiss_guides(self.page)
        if self.page.get_by_text(re.compile(r"有刚刚更新的(?:草稿|章节)")).first.is_visible():
            return False
        return sync.read_open_editor(self.page) == (
            chapter.title, sync.platform_body(chapter.body), str(chapter.number)
        )

    def open_temporary_editor(self, chapter: sync.Chapter) -> sync.Chapter:
        if self.state.get("temporary_draft"):
            raise sync.SyncError("上一条临时草稿仍待回收。")
        temporary = make_temp_chapter(chapter)
        self.page.goto(sync.manage_url(self.config, "2"), wait_until="domcontentloaded", timeout=25_000)
        address = sync.new_draft_url(self.page, self.config)
        record = {"title": temporary.title, "item_id": None, "hash": temporary.digest}
        self.state["temporary_draft"] = record
        self.checkpoint()
        self.page.goto(address, wait_until="domcontentloaded", timeout=25_000)
        self.page.wait_for_url(re.compile(r"/publish/[0-9]+/?\?.*enter_from=newdraft"), timeout=20_000)
        item_id = sync.editor_item_id(self.page, self.config)
        sync.dismiss_guides(self.page)
        sync.assert_new_draft_editor_opened(self.page, temporary)
        if (sync.read_open_editor(self.page) != ("", "", "")
                or not self.catalog.claim_new_draft(item_id)):
            raise sync.SyncError("新建草稿没有返回可确认的全新空白编辑器。")
        record["item_id"] = item_id
        self.checkpoint()
        sync.fill_editor(self.page, temporary, is_new=False)
        sync.save_draft(self.page, temporary)
        address = urllib.parse.urlsplit(self.page.url)
        saved = urllib.parse.urlunsplit(address._replace(query="enter_from=modifydraft", fragment=""))
        sync.goto_page(self.page, saved)
        if (sync.editor_item_id(self.page, self.config) != item_id or sync.read_open_editor(self.page) !=
                (temporary.title, sync.platform_body(temporary.body), "")):
            raise sync.SyncError("临时草稿服务器回读与待检版本不一致。")
        return temporary

    def first_draft_page(self) -> list[dict[str, Any]]:
        with self.page.expect_response(
            lambda response: sync.is_writer_get(response, sync.DRAFT_LIST_PATH,
                                                page_index=0, book_id=self.config["book_id"]),
            timeout=sync.CATALOG_TIMEOUT_MS,
        ) as reply:
            self.page.goto(sync.manage_url(self.config, "2"), wait_until="commit", timeout=25_000)
        rows = sync.writer_list_data(reply.value, "草稿箱").get("draft_list")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise sync.SyncError("草稿箱没有返回可验证的目录。")
        sync.remember_draft_pages(self.config, 1, rows)
        return rows

    def find_temp_link(self, item_id: str) -> Any:
        sync.goto_page(self.page, sync.manage_url(self.config, "2"))
        link = self.page.locator(f'tr a[href*="/publish/{item_id}/"][href*="modifydraft"]')
        cached = sync.cached_draft_item_page(self.config, item_id)
        if cached and sync.goto_manage_page_number(self.page, cached) and link.count() == 1 and link.is_visible():
            return link
        if sync.current_manage_page_number(self.page) != 1 and not sync.goto_manage_page_number(self.page, 1):
            raise sync.SyncError("未能回到草稿箱第一页，无法核实待回收草稿。")
        for _ in range(self.config["max_manage_pages"]):
            if link.count() == 1 and link.is_visible():
                return link
            if not sync.click_next_manage_page(self.page):
                break
        raise sync.SyncError(f"草稿箱里找不到已验证的临时稿 ID {item_id}。")

    def cleanup_pending(self, *, expect_present: bool = False) -> None:
        record = self.state.get("temporary_draft")
        if not record:
            return
        title, item_id = record.get("title"), record.get("item_id")
        if (not isinstance(title, str) or not TEMP_TITLE.fullmatch(title)
                or (item_id is not None and (not isinstance(item_id, str) or not re.fullmatch(r"[0-9]+", item_id)))
                or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("hash", "")))):
            raise sync.SyncError("临时稿记录的身份不完整，无法自动回收。")

        def matching_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if item_id is not None:
                return [row for row in rows if str(row.get("item_id")) == item_id]
            return [row for row in rows if row.get("title") == draft_display_title(title)]

        candidates = matching_rows(self.first_draft_page())
        if not candidates:
            candidates = matching_rows(sync.read_draft_catalog(self.page, self.config))
        if len(candidates) > 1:
            raise sync.SyncError("草稿列表有多个相同身份的条目，无法确认临时稿。")
        if not candidates and expect_present and item_id is not None:
            raise sync.SyncError(f"并行检测中未能核对临时稿 {title}，保留待回收记录。")
        if candidates:
            row = candidates[0]
            if row.get("index") != -1 or row.get("title") not in {draft_display_title(title), EMPTY_DRAFT_TITLE}:
                raise sync.SyncError(f"临时稿 {title} 的标题或章号已变更，无法确认回收。")
            target_id = draft_item_id(row)
            self.delete_temporary(target_id, title, record["hash"], row["title"])
            print(f"已回收临时草稿 {title}。", flush=True)
        self.state["temporary_draft"] = None
        self.checkpoint()

    def delete_temporary(self, item_id: str, title: str, digest: str, label: str) -> None:
        link = self.find_temp_link(item_id)
        address = urllib.parse.urljoin(self.page.url, link.get_attribute("href") or "")
        sync.assert_book_editor_url(address, self.config)
        sync.goto_page(self.page, address)
        saved_title, body, serial = sync.read_open_editor(self.page)
        if (sync.editor_item_id(self.page, self.config) != item_id or serial or
                saved_title not in {"", title} or (body and sync.chapter_digest(saved_title, body) != digest)):
            raise sync.SyncError(f"临时稿 {title} 的服务器内容已变更，无法确认回收。")

        link = self.find_temp_link(item_id)
        row = link.locator("xpath=ancestor::tr")
        title_control = row.get_by_text(label, exact=True) if label == EMPTY_DRAFT_TITLE else row.locator('a[href*="/preview/"]')
        if title_control.count() != 1 or title_control.inner_text(timeout=6000).strip() != label:
            raise sync.SyncError("临时稿列表在回收前发生变化。")
        row.locator(".icon-delete.tomato-delete").click(timeout=10_000)
        dialog = find_confirm_dialog(self.page, DELETE_CONFIRM)
        with self.page.expect_response(lambda response: writer_post(response, DELETE_PATH),
                                       timeout=25_000) as removed:
            dialog.get_by_role("button", name="删除", exact=True).click(timeout=10_000)
        response = removed.value
        request = response.request.post_data_json
        if (not isinstance(request, dict) or request.get("item_id") != item_id
                or request.get("book_id") != self.config["book_id"] or request.get("is_draft") != "1"):
            raise sync.SyncError("回收请求没有对应登记的临时草稿。")
        read_reply(response, "删除临时草稿")
        link.wait_for(state="detached", timeout=12_000)
