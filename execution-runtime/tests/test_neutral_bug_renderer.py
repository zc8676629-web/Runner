"""新产品可直接使用中性中文缺陷模板，图片仍复用公共证据回调。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runner_core.contracts import NeutralHooks


class NeutralBugRendererTests(unittest.TestCase):
    def test_generic_template_preserves_original_facts_and_image_callback(self):
        finding = {
            "id": "FIXTURE-1",
            "title": "页面未显示指定文件名",
            "object": {"id": "fixture", "url": "https://example.test/item/fixture"},
            "observed_at": "2026-11-17T00:00:00Z",
            "steps": [{"text": "上传固定测试文件并发送", "images": [{"path": "fixture.png"}]}],
            "actual": "只显示占位文字",
            "expected": "显示文件名胶囊",
            "expected_source": "对应版本需求基线",
            "evidence_source": "当前DOM回读",
        }
        seen = []

        def render_image(image):
            seen.append(image)
            return "固定图片引用"

        text = NeutralHooks().render_bug(finding, render_image)
        for value in (
            finding["title"],
            finding["actual"],
            finding["expected"],
            finding["expected_source"],
            finding["evidence_source"],
            "固定图片引用",
        ):
            self.assertIn(value, text)
        self.assertEqual(seen, finding["steps"][0]["images"])
