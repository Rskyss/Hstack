"""产品纯净度与说明书结构检查（仅用通用脱敏模式，不含任何个人敏感字面量）。"""

import re
import unittest
from pathlib import Path

PRODUCT = Path(__file__).resolve().parent.parent

GENERIC_FORBIDDEN_PATTERNS = {
    "UUID": re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I),
    "常见本机绝对路径": re.compile(r"/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/"),
    "常见明文 API Key 前缀": re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b"),
}


class TestSkillDocAndPurity(unittest.TestCase):
    def test_skill_md_exists_and_has_key_sections(self):
        doc = (PRODUCT / "SKILL.md").read_text(encoding="utf-8")
        for kw in (
            "name: trade-journal",
            "TRADE_JOURNAL_HOME",
            "open",
            "add",
            "trim",
            "close",
            "stats",
            "selfcheck",
            "--backfill",
            "退出码",
            "不构成任何买卖建议",
        ):
            self.assertIn(kw, doc)

    def test_no_generic_secrets_or_local_paths_in_product(self):
        hits = []
        for path in sorted(PRODUCT.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.name == "test_skill_doc.py":
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for label, pat in GENERIC_FORBIDDEN_PATTERNS.items():
                m = pat.search(text)
                if m:
                    hits.append("{}: {} ({})".format(path.relative_to(PRODUCT), label, m.group(0)))
        self.assertEqual(hits, [], "产品目录发现通用敏感模式:\n" + "\n".join(hits))

    def test_no_pycache_in_product(self):
        caches = [str(p.relative_to(PRODUCT)) for p in PRODUCT.rglob("__pycache__")]
        self.assertEqual(caches, [])


if __name__ == "__main__":
    unittest.main()
