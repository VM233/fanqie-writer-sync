import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fanqie_risk_browser as browser
import fanqie_risk_check as risk
import fanqie_sync as sync


def reply(items):
    return {"code": 0, "data": {"pre_audit_result": {"doc_version": 8, "order": 0, "risk_texts": items}}}


class RiskRecordTests(unittest.TestCase):
    def test_old_state_retains_receipts_and_temporary_draft_when_upgraded(self):
        draft = {"title": "稿件检测临时a123456789ab", "item_id": "200", "hash": "a" * 64}
        older = {
            "version": 1, "book_id": "100", "chapters": {"1": {"risks": [], "hash": "b" * 64}},
            "failures": {"2": {"message": "连接中断"}}, "temporary_draft": draft,
        }
        with patch.object(sync, "load_json", return_value=older.copy()):
            current = risk.load_risk_state(Path("state.json"), "100")
        self.assertEqual(2, current["version"])
        self.assertEqual(older["chapters"], current["chapters"])
        self.assertEqual(older["failures"], current["failures"])
        self.assertEqual({"legacy": draft}, current["temporary_drafts"])

    def test_only_confirmed_complete_reply_is_a_success(self):
        self.assertEqual(browser.decode_audit(reply([]))["risk_count"], 0)
        result = browser.decode_audit(reply([{"text": "甲说了一句。", "reasons": ["风险甲", "风险乙"]}]))
        self.assertEqual(result["risk_count"], 1)
        self.assertEqual(result["hits"][0]["reasons"], ["风险甲", "风险乙"])
        for bad in ({"code": 0, "data": {}}, {"code": 429},
                    reply([{"text": "没有分类。"}]), reply([{"text": "", "reasons": ["风险甲"]}])):
            with self.subTest(bad=bad), self.assertRaises(sync.SyncError):
                browser.decode_audit(bad)

    def test_exact_cross_paragraph_excerpt_and_repeated_text(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "稿.txt"
            path.write_text("第1章 示例\n\n重复一句。\n上半段接着说。\n\n下半段补充。\n重复一句。\n", encoding="utf-8")
            sources = risk.read_sources(path)
            hits = browser.decode_audit(reply([
                {"text": "接着说。 下半段", "reasons": ["范围风险"]},
                {"text": "重复一句。", "reasons": ["可能重复"]},
                {"text": "截断回执", "reasons": ["待定位"]},
            ]))["hits"]
            located = risk.localize_risks(sources[1], hits)
            self.assertEqual([item["position"] for item in located], ["verified", "candidates", "unlocated"])
            self.assertEqual(located[0]["paragraphs"][0], {"index": 2, "line": 4, "text": "上半段接着说。"})
            self.assertEqual([item["line"] for item in located[0]["paragraphs"]], [4, 6])
            self.assertEqual([item["line"] for item in located[1]["paragraphs"]], [3, 7])

    def test_report_uses_current_version_and_recheck_replaces_old_risk(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, state_path, report_path = root / "稿.txt", root / "state.json", root / "report.md"
            path.write_text("第1章 示例\n触发词所在段落。\n第2章 另一章\n还没检测。\n", encoding="utf-8")
            sources = risk.read_sources(path)
            state = risk.load_risk_state(state_path, "100")
            state["chapters"]["1"] = risk.check_record(
                sources[1], {**browser.decode_audit(reply([{"text": "触发词", "reasons": ["风险甲"]}])), "via": "已有草稿"})
            risk.save_report(report_path, sources, state)
            self.assertIn("触发词所在段落", report_path.read_text(encoding="utf-8"))
            self.assertFalse(risk.needs_check(sources[1], state))
            self.assertTrue(risk.needs_check(sources[2], state))

            state["failures"]["1"] = {"hash": sources[1].chapter.digest, "message": "连接失败"}
            self.assertTrue(risk.needs_check(sources[1], state))
            path.write_text("第1章 示例\n\n风险已经修整。\n第2章 另一章\n还没检测。\n", encoding="utf-8")
            sources = risk.read_sources(path)
            self.assertTrue(risk.needs_check(sources[1], state))
            risk.save_report(report_path, sources, state)
            self.assertNotIn("触发词", report_path.read_text(encoding="utf-8"))

            state["chapters"]["1"] = risk.check_record(
                sources[1], {**browser.decode_audit(reply([])), "via": "已有草稿"})
            state["failures"].pop("1")
            sync.save_json(state_path, state)
            risk.save_report(report_path, sources, risk.load_risk_state(state_path, "100"))
            self.assertFalse(risk.needs_check(sources[1], state))
            self.assertIn("没有已记录的风险项", report_path.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["chapters"]["1"]["risks"], [])
            with self.assertRaises(sync.SyncError):
                risk.load_risk_state(state_path, "101")

    def test_repeating_folder_numbers_fails_before_opening_browser(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("一.txt", "二.txt"):
                (root / name).write_text("第1章 初见\n正文。\n", encoding="utf-8")
            with self.assertRaisesRegex(sync.SyncError, "重复出现第1章"):
                risk.read_sources(root)

    def test_target_menu_range_and_explicit_recheck(self):
        args = risk.build_parser().parse_args([])
        with patch("builtins.input", side_effect=["2", "3-7", "r"]):
            self.assertEqual(risk.choose_targets(args, {1, 3, 5, 7, 11}), ({3, 5, 7}, True))
        explicit = risk.build_parser().parse_args(["--chapters", "3，11"])
        self.assertEqual(risk.choose_targets(explicit, {1, 3, 11}), ({3, 11}, False))
        with self.assertRaisesRegex(sync.SyncError, "本地没有"):
            risk.choose_targets(explicit, {1, 3})
        self.assertEqual(risk.scoped_numbers("range", "1-9999999999", {1, 11}), {1, 11})


class RiskBrowserTests(unittest.TestCase):
    def setUp(self):
        self.chapter = sync.parse_chapters("第7章 示例\n正文。\n")[7]
        self.state = {"temporary_draft": None}
        self.engine = browser.RiskBrowser(Mock(), {"book_id": "100"}, self.state, Mock())

    def test_quota_notice_is_separate_from_an_empty_result(self):
        self.assertIsNotNone(browser.CHAPTER_QUOTA.search("（本章节使用剩余次数为0次）"))
        self.assertIsNotNone(browser.CHAPTER_QUOTA.search("本章节内容风险检测功能剩余使用次数为0次。"))
        self.assertIsNone(browser.CHAPTER_QUOTA.search("风险提示 (0)"))
        self.assertIsNone(browser.CHAPTER_QUOTA.search("检测过于频繁，请稍后重试"))

    def test_original_quota_switches_to_one_owned_temporary_draft(self):
        temporary = browser.make_temp_chapter(self.chapter)
        with (patch.object(self.engine, "open_matching_editor", side_effect=[True, False]),
              patch.object(self.engine, "open_temporary_editor", return_value=temporary) as create,
              patch.object(browser, "detect_in_editor", side_effect=[browser.ChapterQuotaExhausted(),
                            browser.decode_audit(reply([]))]) as check):
            result = self.engine.check(self.chapter)
        create.assert_called_once_with(self.chapter)
        self.assertEqual([call.args[-1] for call in check.call_args_list], [self.chapter, temporary])
        self.assertIn("次数已用完", result["via"])

    def test_general_failure_does_not_create_another_draft(self):
        with (patch.object(self.engine, "open_matching_editor", return_value=True),
              patch.object(self.engine, "open_temporary_editor") as create,
              patch.object(browser, "detect_in_editor", side_effect=sync.SyncError("HTTP 429")),
              self.assertRaisesRegex(sync.SyncError, "429")):
            self.engine.check(self.chapter)
        create.assert_not_called()

    def test_published_spelling_only_falls_back_to_manuscript_audit(self):
        temporary = browser.make_temp_chapter(self.chapter)
        with (patch.object(self.engine, "open_matching_editor", side_effect=[True, False]),
              patch.object(self.engine, "open_temporary_editor", return_value=temporary) as create,
              patch.object(browser, "detect_in_editor", side_effect=[browser.PublishedRiskUnavailable(),
                            browser.decode_audit(reply([]))])):
            result = self.engine.check(self.chapter)
        create.assert_called_once_with(self.chapter)
        self.assertIn("已发布编辑页仅提供智能纠错", result["via"])

    def test_risk_check_reuses_catalog_id_for_existing_draft(self):
        self.engine.catalog = browser.RiskCatalog(
            rows={"2": [{"index": -1, "title": "第7章 示例", "item_id": "501"}]}
        )
        self.engine.page.get_by_text.return_value.first.is_visible.return_value = False
        with (
            patch.object(sync, "open_existing_editor") as open_editor,
            patch.object(sync, "read_open_editor", return_value=(self.chapter.title, self.chapter.body, "7")),
        ):
            self.assertTrue(self.engine.open_matching_editor(self.chapter, "2"))
        open_editor.assert_called_once_with(
            self.engine.page, self.engine.config, self.chapter, "2", restore_draft=False, expected_item_id="501",
        )

    def test_cleanup_needs_exact_item_id_title_and_unnumbered_draft(self):
        temp = browser.make_temp_chapter(self.chapter)
        record = {"title": temp.title, "item_id": "501", "hash": temp.digest}
        label = browser.draft_display_title(temp.title)
        self.state["temporary_draft"] = record
        with (patch.object(self.engine, "first_draft_page",
                           return_value=[{"item_id": "501", "title": "第7章 已被修改", "index": 7}]),
              patch.object(self.engine, "delete_temporary") as delete,
              self.assertRaisesRegex(sync.SyncError, "标题或章号已变更")):
            self.engine.cleanup_pending()
        delete.assert_not_called()
        self.assertEqual(self.state["temporary_draft"], record)
        with (patch.object(self.engine, "first_draft_page",
                           return_value=[{"item_id": "500", "title": label, "index": -1},
                                         {"item_id": "501", "title": label, "index": -1}]),
              patch.object(self.engine, "delete_temporary") as delete):
            self.engine.cleanup_pending()
        delete.assert_called_once_with("501", temp.title, temp.digest, label)
        self.assertIsNone(self.state["temporary_draft"])

    def test_concurrent_cleanup_keeps_unconfirmed_journal_entry(self):
        temp = browser.make_temp_chapter(self.chapter)
        self.state["temporary_draft"] = {"title": temp.title, "item_id": "501", "hash": temp.digest}
        with (patch.object(self.engine, "first_draft_page", return_value=[]),
              patch.object(sync, "read_draft_catalog", return_value=[]),
              patch.object(self.engine, "delete_temporary") as delete,
              self.assertRaisesRegex(sync.SyncError, "保留待回收记录")):
            self.engine.cleanup_pending(expect_present=True)
        delete.assert_not_called()
        self.assertEqual("501", self.state["temporary_draft"]["item_id"])


if __name__ == "__main__":
    unittest.main()
