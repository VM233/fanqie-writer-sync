import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event
from unittest import mock

import fanqie_sync


SAMPLE = """书名：测试

==========第1章 第一章==========

第一段。

第二段。

==========第2章 第二章==========

另一章。
"""


class ChapterParserTests(unittest.TestCase):
    def test_parse_equal_wrapped_headings(self):
        chapters = fanqie_sync.parse_chapters(SAMPLE)
        self.assertEqual([1, 2], list(chapters))
        self.assertEqual("第一章", chapters[1].title)
        self.assertEqual("第一段。\n\n第二段。", chapters[1].body)
        self.assertEqual("另一章。", chapters[2].body)

    def test_digest_normalizes_line_endings_and_trailing_spaces(self):
        left = fanqie_sync.chapter_digest("标题", "甲\r\n\r\n乙  \r\n")
        right = fanqie_sync.chapter_digest("标题", "甲\n\n乙")
        self.assertEqual(left, right)

    def test_platform_body_removes_all_blank_lines(self):
        self.assertEqual(
            "第一段。\n第二段。\n第三段。",
            fanqie_sync.platform_body("第一段。\n\n第二段。\n   \n第三段。\n"),
        )

    def test_duplicate_chapter_number_is_rejected(self):
        text = "第1章 甲\n正文\n第1章 乙\n正文"
        with self.assertRaises(fanqie_sync.SyncError):
            fanqie_sync.parse_chapters(text)

    def test_chapter_selection(self):
        self.assertEqual({1, 3, 5, 6, 7}, fanqie_sync.parse_chapter_selection("1,3,5-7"))

    def test_volume_rules_use_latest_matching_boundary(self):
        config = {
            "volume_rules": [
                {"start_chapter": 1, "volume": "第一卷"},
                {"start_chapter": 60, "volume": "第二卷"},
            ]
        }
        self.assertEqual("第一卷", fanqie_sync.volume_for_chapter(config, 59))
        self.assertEqual("第二卷", fanqie_sync.volume_for_chapter(config, 60))
        self.assertEqual("第二卷", fanqie_sync.volume_for_chapter(config, 99))

    def test_split_chapter_uses_only_first_heading(self):
        text = "\ufeff第12章 测试章(图)\r\n正文。\r\n\r\n第3章 引用内容\r\n后文。"
        chapters = fanqie_sync.parse_chapter_directory([("第012章 测试章(图).txt", text)], "示例")
        self.assertEqual(list(chapters), [12])
        self.assertEqual(chapters[12].title, "测试章(图)")
        self.assertEqual(chapters[12].body, "正文。\n\n第3章 引用内容\n后文。")

    def test_split_chapter_rejects_wrong_number_and_duplicates(self):
        with self.assertRaisesRegex(fanqie_sync.SyncError, "文件名与章首章号不符"):
            fanqie_sync.parse_chapter_directory([("第002章.txt", "第1章 标题\n正文")], "示例")
        files = [("甲.txt", "第1章 甲\n正文"), ("乙.txt", "第1章 乙\n正文")]
        with self.assertRaisesRegex(fanqie_sync.SyncError, "重复第1章"):
            fanqie_sync.parse_chapter_directory(files, "示例")

    def test_first_run_with_no_baseline_cannot_inherit_an_old_git_state(self):
        chapter = fanqie_sync.parse_chapters("第1章 标题\n正文")[1]
        state = {"chapters": {}, "last_successful_git_commit": "old-git-marker"}
        config = {"baseline_ref": None}
        with mock.patch.object(fanqie_sync, "load_state", return_value=state), mock.patch.object(
            fanqie_sync, "current_and_baseline", return_value=(Path("."), {1: chapter}, {})
        ) as load:
            _, _, changes = fanqie_sync.calculate_changes(config)
        self.assertIsNone(load.call_args.args[0]["baseline_ref"])
        self.assertEqual(changes[0].compared_against, "no-baseline")

    def test_local_override_preserves_shared_browser_options(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / fanqie_sync.CONFIG_NAME
            fanqie_sync.save_json(settings, {
                "book_name": "示例书", "manuscript": "正文", "browser": {"headless": True},
            })
            fanqie_sync.save_json(root / "fanqie_sync_config.local.json", {
                "book_id": "123", "browser": {"channel": "chrome"},
            })
            config = fanqie_sync.load_config(settings)
            self.assertEqual(config["manuscript"], root / "正文")
            self.assertEqual(config["book_id"], "123")
            self.assertTrue(config["browser"]["headless"])
            self.assertEqual(config["browser"]["channel"], "chrome")

    def test_chapter_page_index_is_separate_per_volume(self):
        config = {}
        fanqie_sync.remember_chapter_pages(config, "第一卷", 4, [1, 2, 3])
        fanqie_sync.remember_chapter_pages(config, "第二卷", 2, [60, 61])
        self.assertEqual(
            4, fanqie_sync.cached_chapter_page(config, "第一卷", 2)
        )
        self.assertEqual(
            2, fanqie_sync.cached_chapter_page(config, "第二卷", 60)
        )
        self.assertIsNone(
            fanqie_sync.cached_chapter_page(config, "第一卷", 60)
        )
        self.assertEqual(
            ("第二卷", 2), fanqie_sync.cached_chapter_location(config, 60)
        )

    def test_disabled_page_cache_does_not_record_locations(self):
        config = {"_published_lookup_cache_enabled": False}
        fanqie_sync.remember_chapter_pages(config, "第二卷", 2, [60, 61])
        self.assertNotIn("_published_page_index", config)
        self.assertNotIn("_published_chapter_locations", config)

    def test_cached_chapter_page_is_opened_without_scanning_prior_pages(self):
        config = {"max_manage_pages": 30}
        fanqie_sync.remember_chapter_pages(config, "第一卷", 4, [20])
        found = (object(), "第20章 测试")
        with mock.patch.object(
            fanqie_sync, "goto_manage_page_number", return_value=True
        ) as goto_page_number, mock.patch.object(
            fanqie_sync, "index_and_find_on_current_page", return_value=found
        ), mock.patch.object(
            fanqie_sync,
            "click_next_manage_page",
            side_effect=AssertionError("命中页码缓存后不应逐页扫描"),
        ):
            result = fanqie_sync.scan_current_volume_pages(
                object(),
                config,
                20,
                volume="第一卷",
                use_page_cache=True,
            )
        self.assertEqual(found, result)
        goto_page_number.assert_called_once_with(mock.ANY, 4)

    def test_global_chapter_location_skips_unrelated_volumes(self):
        config = {
            "book_id": "1",
            "book_name": "测试",
            "volume_rules": [],
            "max_manage_pages": 30,
        }
        fanqie_sync.remember_chapter_pages(config, "第二卷", 4, [67])
        found = (object(), "第67章 测试")
        with mock.patch.object(fanqie_sync, "goto_page"), mock.patch.object(
            fanqie_sync, "is_logged_in", return_value=True
        ), mock.patch.object(fanqie_sync, "dismiss_guides"), mock.patch.object(
            fanqie_sync, "list_manage_volumes", return_value=["第一卷", "第二卷"]
        ), mock.patch.object(
            fanqie_sync, "select_manage_volume"
        ) as select_volume, mock.patch.object(
            fanqie_sync, "scan_current_volume_pages", return_value=found
        ) as scan_pages, mock.patch("builtins.print") as print_line:
            result = fanqie_sync.find_chapter_row(object(), config, 67, "1")
        self.assertEqual(found, result)
        print_line.assert_called_once_with(
            "章节索引命中：第67章位于第二卷第4页，直接跳转。"
        )
        select_volume.assert_called_once_with(mock.ANY, "第二卷")
        scan_pages.assert_called_once_with(
            mock.ANY,
            config,
            67,
            volume="第二卷",
            use_page_cache=True,
            announce_cache_hit=False,
        )

    def test_post_submit_lookup_can_silence_cache_hit_messages(self):
        config = {
            "book_id": "1",
            "book_name": "测试",
            "volume_rules": [],
            "max_manage_pages": 30,
        }
        fanqie_sync.remember_chapter_pages(config, "第二卷", 4, [67])
        found = (object(), "第67章 测试")
        with mock.patch.object(fanqie_sync, "goto_page"), mock.patch.object(
            fanqie_sync, "is_logged_in", return_value=True
        ), mock.patch.object(fanqie_sync, "dismiss_guides"), mock.patch.object(
            fanqie_sync, "list_manage_volumes", return_value=["第一卷", "第二卷"]
        ), mock.patch.object(
            fanqie_sync, "select_manage_volume"
        ), mock.patch.object(
            fanqie_sync, "scan_current_volume_pages", return_value=found
        ) as scan_pages, mock.patch("builtins.print") as print_line:
            result = fanqie_sync.find_chapter_row(
                object(), config, 67, "1", announce_cache_hits=False
            )
        self.assertEqual(found, result)
        print_line.assert_not_called()
        scan_pages.assert_called_once_with(
            mock.ANY,
            config,
            67,
            volume="第二卷",
            use_page_cache=True,
            announce_cache_hit=False,
        )

    def test_single_chapter_lookup_ignores_existing_location_index(self):
        config = {
            "book_id": "1",
            "book_name": "测试",
            "volume_rules": [],
            "max_manage_pages": 30,
            "_published_lookup_cache_enabled": False,
            "_published_chapter_locations": {
                "20": {"volume": "第二卷", "page": 4}
            },
        }
        found = (object(), "第20章 测试")
        with mock.patch.object(fanqie_sync, "goto_page"), mock.patch.object(
            fanqie_sync, "is_logged_in", return_value=True
        ), mock.patch.object(fanqie_sync, "dismiss_guides"), mock.patch.object(
            fanqie_sync, "list_manage_volumes", return_value=["第一卷", "第二卷"]
        ), mock.patch.object(
            fanqie_sync, "select_manage_volume"
        ) as select_volume, mock.patch.object(
            fanqie_sync, "scan_current_volume_pages", return_value=found
        ) as scan_pages:
            result = fanqie_sync.find_chapter_row(object(), config, 20, "1")
        self.assertEqual(found, result)
        select_volume.assert_called_once_with(mock.ANY, "第一卷")
        scan_pages.assert_called_once_with(
            mock.ANY,
            config,
            20,
            volume="第一卷",
            use_page_cache=False,
            announce_cache_hit=True,
        )

    def test_pagination_limit_cannot_be_reported_as_a_missing_chapter(self):
        with mock.patch.object(fanqie_sync, "current_manage_page_number", return_value=1), mock.patch.object(
            fanqie_sync, "chapter_row_on_current_page", return_value=None
        ), mock.patch.object(fanqie_sync, "click_next_manage_page", return_value=True):
            with self.assertRaisesRegex(fanqie_sync.SyncError, "达到 max_manage_pages"):
                fanqie_sync.scan_current_volume_pages(object(), {"max_manage_pages": 1}, 67)

    def test_page_estimate_uses_visible_sequence_but_skips_unsorted_drafts(self):
        guess = fanqie_sync.estimate_chapter_page
        self.assertEqual(guess(9, list(range(151, 136, -1)), 1, 10), 10)
        self.assertEqual(guess(44, [1, 4, 7, 10, 13], 1, 6), 3)
        self.assertIsNone(guess(9, [151, 122, 148], 1, 10))

    def test_hidden_page_uses_native_five_page_control(self):
        page = object()
        jump = object()
        controls = [(number, "", object()) for number in range(1, 6)]
        controls += [(None, "向后 5 页", jump), (10, "", object())]
        with mock.patch.object(fanqie_sync, "selected_manage_page_number", return_value=1), mock.patch.object(
            fanqie_sync, "pagination_items", return_value=controls
        ), mock.patch.object(fanqie_sync, "click_manage_page_control") as click:
            self.assertTrue(fanqie_sync.goto_manage_page_number(page, 6))
        click.assert_called_once_with(page, jump, 6)

    def test_draft_page_index_handles_chapter_number_in_title(self):
        config = {"max_manage_pages": 10}
        row = {"index": -1, "title": "第9章 测试", "item_id": "123"}
        fanqie_sync.remember_draft_pages(config, 10, [row])
        self.assertEqual(fanqie_sync.cached_draft_item_page(config, "123"), 10)
        found = (object(), "第9章 测试")
        with mock.patch.object(fanqie_sync, "goto_manage_page_number", return_value=True) as jump, mock.patch.object(
            fanqie_sync, "chapter_row_on_current_page", return_value=found
        ), mock.patch.object(fanqie_sync, "click_next_manage_page", side_effect=AssertionError("不应逐页找已索引章节")):
            self.assertEqual(fanqie_sync.scan_current_volume_pages(object(), config, 9, page_type="2"), found)
        jump.assert_called_once_with(mock.ANY, 10)

    def test_wrong_estimate_returns_to_unchecked_pages_without_skipping_target(self):
        current = 1
        found = (object(), "第9章 测试")
        looked = []

        def jump(_page, target):
            nonlocal current
            current = target
            return True

        def row(_page, _number):
            looked.append(current)
            return found if current == 3 else None

        def entries(_page):
            numbers = range(151, 136, -1) if current == 1 else [18, 3, 14]
            return [(number, None, "") for number in numbers]

        with mock.patch.object(fanqie_sync, "current_manage_page_number", side_effect=lambda _: current), mock.patch.object(
            fanqie_sync, "goto_manage_page_number", side_effect=jump
        ), mock.patch.object(fanqie_sync, "click_next_manage_page", side_effect=jump), mock.patch.object(
            fanqie_sync, "chapter_row_on_current_page", side_effect=row
        ), mock.patch.object(fanqie_sync, "indexed_chapter_rows_on_current_page", side_effect=entries), mock.patch.object(
            fanqie_sync, "pagination_items", return_value=[(10, "", None)]
        ):
            self.assertEqual(
                fanqie_sync.scan_current_volume_pages(object(), {"max_manage_pages": 10}, 9, page_type="2"), found
            )
        self.assertEqual(looked, [1, 10, 2, 3])

    def test_existing_draft_on_later_page_is_reopened(self):
        page, row, link = mock.Mock(), mock.Mock(), mock.Mock()
        page.url = "https://fanqienovel.com/main/writer/chapter-manage/1?type=2"
        link.get_attribute.return_value = "/main/writer/1/publish/2?enter_from=modifydraft"
        chapter = fanqie_sync.parse_chapters("第75章 测试\n正文")[75]
        config = {"book_id": "1", "book_name": "示例"}
        with mock.patch.object(fanqie_sync, "goto_page") as goto, mock.patch.object(
            fanqie_sync, "scan_current_volume_pages", return_value=(row, "第75章 测试")
        ) as scan, mock.patch.object(fanqie_sync, "dismiss_guides"), mock.patch.object(
            fanqie_sync, "continue_latest_draft"
        ), mock.patch.object(fanqie_sync, "visible_locator", return_value=link):
            self.assertIs(fanqie_sync.open_draft_editor(page, config, chapter), page)
        scan.assert_called_once_with(page, config, 75, page_type="2")
        goto.assert_called_with(page, "https://fanqienovel.com/main/writer/1/publish/2?enter_from=modifydraft")

    def test_accepted_local_deletion_is_not_reported_again(self):
        previous = fanqie_sync.Chapter(70, "旧章", "正文", 0, 0, "old")
        state = {
            "chapters": {},
            "ignored_deleted_chapters": {"70": {"accepted_at": "now"}},
        }
        config = {"baseline_ref": "HEAD"}
        with mock.patch.object(fanqie_sync, "load_state", return_value=state), mock.patch.object(
            fanqie_sync,
            "current_and_baseline",
            return_value=(Path("."), {}, {70: previous}),
        ):
            _, _, changes = fanqie_sync.calculate_changes(config)
        self.assertEqual([], changes)

    def test_reintroduced_accepted_chapter_becomes_added(self):
        previous = fanqie_sync.Chapter(70, "旧章", "正文", 0, 0, "old")
        current = fanqie_sync.Chapter(70, "新章", "新正文", 0, 0, "new")
        state = {
            "chapters": {},
            "ignored_deleted_chapters": {"70": {"accepted_at": "now"}},
        }
        config = {"baseline_ref": "HEAD"}
        with mock.patch.object(fanqie_sync, "load_state", return_value=state), mock.patch.object(
            fanqie_sync,
            "current_and_baseline",
            return_value=(Path("."), {70: current}, {70: previous}),
        ):
            _, _, changes = fanqie_sync.calculate_changes(config)
        self.assertEqual([(70, "added")], [(item.number, item.kind) for item in changes])

    def test_non_chapter_content_warning_is_a_known_publish_dialog(self):
        text = (
            "提示 非章节内容请使用‘作者有话说’功能，"
            "章末附带无关内容可能会影响章节审核结果。是否确定提交？"
        )
        self.assertTrue(fanqie_sync.is_intermediate_publish_dialog(text))
        self.assertFalse(fanqie_sync.is_intermediate_publish_dialog("是否删除章节？"))

    def test_save_draft_checks_the_matching_server_response_when_emitted(self):
        page = mock.Mock(url="https://fanqienovel.com/main/writer/1/publish/7?enter_from=newdraft")
        button = mock.Mock()
        response = mock.Mock(url="https://fanqienovel.com/api/author/article/cover_article/v0/", ok=True)
        response.request.method = "POST"
        response.request.post_data_json = {"item_id": "7"}
        response.json.return_value = {"code": 0}
        unrelated = mock.Mock(url=response.url)
        unrelated.request.method = "POST"
        unrelated.request.post_data_json = {"item_id": "8"}
        def emit_responses(**kwargs):
            callback = page.on.call_args.args[1]
            callback(unrelated)
            callback(response)
        button.click.side_effect = emit_responses
        page.locator.return_value.inner_text.return_value = ""
        chapter = fanqie_sync.Chapter(67, "测试", "正文", 0, 0, "hash")
        with mock.patch.object(
            fanqie_sync, "visible_locator", return_value=button
        ), mock.patch.object(
            fanqie_sync, "draft_save_in_progress", return_value=False
        ):
            fanqie_sync.save_draft(page, chapter)
        button.wait_for.assert_called_once_with(state="visible", timeout=10_000)
        button.click.assert_called_once_with(timeout=10_000)
        response.json.assert_called_once_with()
        unrelated.json.assert_not_called()
        page.remove_listener.assert_called_once_with(*page.on.call_args.args)

    def test_save_draft_still_rejects_an_explicit_failure(self):
        page = mock.Mock(url="https://fanqienovel.com/main/writer/1/publish/7?enter_from=modifydraft")
        button = mock.Mock()
        page.locator.return_value.inner_text.return_value = "保存失败"
        chapter = fanqie_sync.Chapter(67, "测试", "正文", 0, 0, "hash")
        with mock.patch.object(
            fanqie_sync, "visible_locator", return_value=button
        ), mock.patch.object(
            fanqie_sync, "draft_save_in_progress", return_value=False
        ), self.assertRaisesRegex(fanqie_sync.SyncError, "草稿保存失败"):
            fanqie_sync.save_draft(page, chapter)

    def test_new_draft_explicitly_saves_after_an_active_autosave(self):
        page = mock.Mock(url="https://fanqienovel.com/main/writer/1/publish/7?enter_from=newdraft")
        button = mock.Mock()
        page.locator.return_value.inner_text.return_value = ""
        chapter = fanqie_sync.Chapter(75, "测试", "正文", 0, 0, "hash")
        with mock.patch.object(
            fanqie_sync, "visible_locator", return_value=button
        ), mock.patch.object(
            fanqie_sync, "draft_save_in_progress", return_value=True
        ), mock.patch.object(
            fanqie_sync, "wait_for_draft_save_idle", return_value=True
        ) as wait_idle:
            fanqie_sync.save_draft(page, chapter)
        button.click.assert_called_once_with(timeout=10_000)
        self.assertEqual(wait_idle.call_args_list, [mock.call(page), mock.call(page)])

    def test_new_draft_navigation_must_reach_a_real_newdraft_editor(self):
        page = mock.Mock()
        page.url = (
            "https://fanqienovel.com/main/writer/1/publish/2"
            "?enter_from=newdraft"
        )
        chapter = fanqie_sync.Chapter(75, "测试", "正文", 0, 0, "hash")
        with mock.patch.object(fanqie_sync, "main_editor") as editor:
            fanqie_sync.assert_new_draft_editor_opened(page, chapter)
        editor.assert_called_once_with(page)

    def test_new_draft_navigation_rejects_a_manage_page(self):
        page = mock.Mock()
        page.url = "https://fanqienovel.com/main/writer/chapter-manage/1?type=2"
        chapter = fanqie_sync.Chapter(75, "测试", "正文", 0, 0, "hash")
        with self.assertRaisesRegex(
            fanqie_sync.SyncError, "没有进入新草稿编辑器"
        ):
            fanqie_sync.assert_new_draft_editor_opened(page, chapter)

    def test_saved_draft_is_verified_by_reloading_current_editor_id(self):
        page = mock.Mock()
        page.url = (
            "https://fanqienovel.com/main/writer/1/publish/2"
            "?enter_from=newdraft"
        )
        chapter = fanqie_sync.Chapter(75, "测试", "正文", 0, 0, "hash")
        with mock.patch.object(fanqie_sync, "goto_page") as goto, mock.patch.object(
            fanqie_sync, "verify_open_editor_exact"
        ) as verify_editor, mock.patch.object(fanqie_sync, "wait_for_editor_serial") as wait_serial, mock.patch.object(
            fanqie_sync,
            "find_saved_draft_row",
            side_effect=AssertionError("有当前草稿ID时不应退出到列表查找"),
        ), mock.patch("builtins.print") as print_line:
            row_text = fanqie_sync.verify_draft_exact(page, {}, chapter)
        goto.assert_called_once_with(page, page.url.replace("enter_from=newdraft", "enter_from=modifydraft"))
        wait_serial.assert_called_once_with(page, chapter)
        verify_editor.assert_called_once_with(page, {}, chapter, "草稿")
        print_line.assert_called_once_with("正在从服务器原地回读第75章草稿。")
        self.assertEqual(
            "第75章 测试 草稿（服务器原地回读已验证）", row_text
        )

    def test_draft_manage_page_still_uses_list_verification_fallback(self):
        page = mock.Mock()
        page.url = "https://fanqienovel.com/main/writer/chapter-manage/1?type=2"
        chapter = fanqie_sync.Chapter(75, "测试", "正文", 0, 0, "hash")
        row = mock.Mock()
        link = mock.Mock()
        link.get_attribute.return_value = "/main/writer/1/publish/2?enter_from=modifydraft"
        with mock.patch.object(
            fanqie_sync, "find_saved_draft_row", return_value=(row, "第75章 测试")
        ), mock.patch.object(
            fanqie_sync, "visible_locator", return_value=link
        ), mock.patch.object(
            fanqie_sync, "goto_page"
        ), mock.patch.object(
            fanqie_sync, "continue_latest_draft"
        ), mock.patch.object(
            fanqie_sync, "verify_open_editor_exact"
        ):
            row_text = fanqie_sync.verify_draft_exact(page, {}, chapter)
        self.assertEqual("第75章 测试", row_text)

    def test_new_draft_verification_retries_until_server_lists_it(self):
        page = mock.Mock()
        chapter = fanqie_sync.Chapter(75, "测试", "正文", 0, 0, "hash")
        found = (object(), "第75章 测试")
        with mock.patch.object(
            fanqie_sync,
            "find_chapter_row",
            side_effect=[fanqie_sync.ChapterNotFound("尚未出现"), found],
        ) as find_row, mock.patch("builtins.print") as print_line:
            result = fanqie_sync.find_saved_draft_row(page, {}, chapter)
        self.assertEqual(found, result)
        self.assertEqual(2, find_row.call_count)
        page.wait_for_timeout.assert_called_once_with(700)
        print_line.assert_called_once_with(
            "服务器草稿列表暂未出现第75章，0.7秒后重试。"
        )

    def test_new_draft_verification_stops_after_short_retry_window(self):
        page = mock.Mock()
        chapter = fanqie_sync.Chapter(75, "测试", "正文", 0, 0, "hash")
        with mock.patch.object(
            fanqie_sync,
            "find_chapter_row",
            side_effect=fanqie_sync.ChapterNotFound("尚未出现"),
        ) as find_row, mock.patch("builtins.print"), self.assertRaisesRegex(
            fanqie_sync.SyncError, "服务器草稿列表仍未出现第75章"
        ):
            fanqie_sync.find_saved_draft_row(page, {}, chapter)
        self.assertEqual(4, find_row.call_count)
        self.assertEqual(
            [mock.call(700), mock.call(1400), mock.call(2400)],
            page.wait_for_timeout.call_args_list,
        )

    def test_each_submission_requires_matching_title_and_status(self):
        page, confirm = mock.Mock(), mock.Mock()
        page.locator.return_value.inner_text.return_value = ""
        chapter = fanqie_sync.parse_chapters("第3章 新标题\n正文")[3]
        with mock.patch.object(fanqie_sync, "reach_final_modal"), mock.patch.object(
            fanqie_sync, "set_ai_declaration"
        ), mock.patch.object(fanqie_sync, "screenshot"), mock.patch.object(
            fanqie_sync, "visible_locator", return_value=confirm
        ), mock.patch.object(fanqie_sync, "visible_dialogs", return_value=[]), mock.patch.object(
            fanqie_sync, "find_chapter_row", return_value=(object(), "第3章 旧标题 已发布")
        ) as lookup:
            with self.assertRaisesRegex(fanqie_sync.SyncError, "章节行不匹配"):
                fanqie_sync.submit_and_verify(page, {}, chapter)
            lookup.return_value = (object(), "第3章 新标题 修改审核中")
            self.assertEqual(
                fanqie_sync.submit_and_verify(page, {}, chapter), "第3章 新标题 修改审核中"
            )
        self.assertEqual(lookup.call_count, 2)

    def test_submission_selects_no_ai_declaration_before_confirming(self):
        page, modal, controls = mock.Mock(), mock.Mock(), mock.Mock()
        page.locator.return_value.inner_text.return_value = ""
        modal.get_by_text.side_effect = lambda text, *, exact: {
            "否": controls.no,
            "确认发布": controls.confirm,
        }[text]
        chapter = fanqie_sync.parse_chapters("第3章 新标题\n正文")[3]
        with (
            mock.patch.object(fanqie_sync, "reach_final_modal", return_value=modal),
            mock.patch.object(fanqie_sync, "visible_locator", side_effect=[None, controls.no, controls.confirm]),
            mock.patch.object(fanqie_sync, "visible_dialogs", return_value=[]),
            mock.patch.object(fanqie_sync, "find_chapter_row", return_value=(object(), "第3章 新标题 修改审核中")),
        ):
            fanqie_sync.submit_and_verify(page, {"ai_declaration": "yes"}, chapter, capture_evidence=False)

        self.assertEqual(
            [mock.call("否", exact=True), mock.call("确认发布", exact=True)],
            modal.get_by_text.call_args_list,
        )
        self.assertEqual([mock.call.no.click(), mock.call.confirm.click()], controls.mock_calls)

    def test_locks_refuse_a_concurrent_owner_and_release(self):
        with tempfile.TemporaryDirectory() as directory:
            lockfile = Path(directory) / "sync.lock"
            with fanqie_sync.exclusive_lock(lockfile):
                with self.assertRaisesRegex(fanqie_sync.SyncError, "正被占用"):
                    with fanqie_sync.exclusive_lock(lockfile):
                        self.fail("两次锁定不应同时成功")
            with fanqie_sync.exclusive_lock(lockfile):
                self.assertTrue(lockfile.is_file())

    def test_page_batch_stops_dispatch_before_a_failed_tab_closes(self):
        both_started = Barrier(2, timeout=3)
        failed_tab_closing = Event()
        other_tab_closed = Event()
        started = []
        completed = []

        @contextmanager
        def open_mock_page(endpoint):
            try:
                yield object(), mock.Mock()
            except fanqie_sync.SyncError:
                failed_tab_closing.set()
                self.assertTrue(other_tab_closed.wait(3))
                raise
            else:
                other_tab_closed.set()

        def edit(page, config, chapter):
            started.append(chapter)
            if chapter in (1, 2):
                both_started.wait()
            if chapter == 1:
                raise fanqie_sync.SyncError("服务暂停")
            if chapter == 2:
                self.assertTrue(failed_tab_closing.wait(3))
            completed.append(chapter)

        with (mock.patch.object(fanqie_sync, "worker_browser_page", side_effect=open_mock_page),
              self.assertRaisesRegex(fanqie_sync.SyncError, "服务暂停")):
            fanqie_sync.run_page_jobs(None, {"_worker_endpoint": "local"}, [1, 2, 3, 4], 2, edit)
        self.assertCountEqual(started, [1, 2])
        self.assertEqual(completed, [2])

    def test_known_editor_id_can_open_its_own_page_without_a_popup(self):
        page = mock.Mock(url="https://fanqienovel.com/main/writer/chapter-manage/100?type=1")
        row = mock.Mock()
        row.locator.return_value.count.return_value = 0
        config = {"book_id": "100"}
        chapter = fanqie_sync.parse_chapters("第3章 测试\n正文")[3]
        with (
            mock.patch.object(fanqie_sync, "find_chapter_row", return_value=(row, "第3章 测试 已发布")),
            mock.patch.object(fanqie_sync, "goto_page") as goto,
            mock.patch.object(fanqie_sync, "editor_item_id", return_value="501"),
            mock.patch.object(fanqie_sync, "dismiss_guides"),
            mock.patch.object(fanqie_sync, "click_open_editor") as click,
        ):
            self.assertIs(page, fanqie_sync.open_existing_editor(
                page, config, chapter, restore_draft=False, expected_item_id="501",
            ))
        goto.assert_called_once_with(page, "https://fanqienovel.com/main/writer/100/publish/501?enter_from=modifychapter")
        click.assert_not_called()

    def test_known_draft_opens_by_catalog_id_and_checks_serial(self):
        page = mock.Mock()
        config = {"book_id": "100"}
        chapter = fanqie_sync.parse_chapters("第77章 示例\n正文")[77]
        with (
            mock.patch.object(fanqie_sync, "find_chapter_row") as lookup,
            mock.patch.object(fanqie_sync, "goto_page") as goto,
            mock.patch.object(fanqie_sync, "editor_item_id", return_value="501"),
            mock.patch.object(fanqie_sync, "dismiss_guides"),
            mock.patch.object(
                fanqie_sync, "wait_for_editor_serial",
                side_effect=[None, fanqie_sync.SyncError("编辑器未显示正确章号")],
            ) as wait_serial,
            mock.patch.object(fanqie_sync, "continue_latest_draft") as restore,
        ):
            self.assertIs(page, fanqie_sync.open_existing_editor(
                page, config, chapter, "2", restore_draft=False, expected_item_id="501",
            ))
            with self.assertRaisesRegex(fanqie_sync.SyncError, "未显示正确章号"):
                fanqie_sync.open_existing_editor(page, config, chapter, "2", expected_item_id="501")
        goto.assert_has_calls([
            mock.call(page, "https://fanqienovel.com/main/writer/100/publish/501/?enter_from=modifydraft")
        ] * 2)
        wait_serial.assert_has_calls([mock.call(page, chapter)] * 2)
        lookup.assert_not_called()
        restore.assert_not_called()

    def test_atomic_json_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            fanqie_sync.save_json(path, {"中文": True})
            self.assertEqual({"中文": True}, fanqie_sync.load_json(path, {}))

    def test_atomic_json_retries_windows_replace_denial(self):
        denied = PermissionError("file is in use")
        denied.winerror = 5
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            fanqie_sync.save_json(path, {"previous": True})
            real_replace = Path.replace

            with mock.patch.object(Path, "replace", autospec=True) as replace:
                def brief_denial(source, target):
                    if replace.call_count == 1:
                        raise denied
                    return real_replace(source, target)

                replace.side_effect = brief_denial
                with mock.patch.object(fanqie_sync.time, "sleep") as sleep:
                    fanqie_sync.save_json(path, {"current": True})
                    sleep.assert_called_once_with(0.05)
                self.assertEqual(2, replace.call_count)
            self.assertEqual({"current": True}, fanqie_sync.load_json(path, {}))

    def test_atomic_json_keeps_previous_version_after_persistent_denial(self):
        denied = PermissionError("file is in use")
        denied.winerror = 32
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            fanqie_sync.save_json(path, {"previous": True})
            with mock.patch.object(Path, "replace", side_effect=denied) as replace:
                with mock.patch.object(fanqie_sync.time, "sleep") as sleep:
                    with self.assertRaises(PermissionError):
                        fanqie_sync.save_json(path, {"current": True})
                self.assertEqual(6, replace.call_count)
                self.assertEqual(5, sleep.call_count)
            self.assertEqual({"previous": True}, fanqie_sync.load_json(path, {}))

    def test_deleted_change_can_be_rendered_without_git_previous(self):
        previous = fanqie_sync.Chapter(3, "旧章", "", 0, 0, "abc")
        change = fanqie_sync.Change("deleted", 3, None, previous, "last-successful-sync")
        self.assertEqual("旧章", change.as_dict()["title"])


if __name__ == "__main__":
    unittest.main()
