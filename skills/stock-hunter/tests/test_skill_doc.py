"""说明书（SKILL.md）与命令行、规则口径的一致性测试（T10）。"""

import re
import unittest
from pathlib import Path

PRODUCT = Path(__file__).resolve().parent.parent
SKILL_MD = PRODUCT / "SKILL.md"
EXAMPLE_CRON_MD = PRODUCT / "examples" / "daily-scan-cron.md"

FORBIDDEN_THRESHOLDS = (
    r"2000\s*万",
    r"200\s*天",
    r"252\s*天",
    r"25\s*[–\-~到至]\s*40",
    r"1\.5\s*倍",
    r"跌超?\s*10%",
    r"跌\s*5%",
    r"跌\s*8%",
    r"最多.{0,6}8\s*只",
    r"最近\s*7\s*天新闻",
    r"30\s*天内.{0,6}财报",
    r"5、10、20",
    r"20\s*个交易日内",
    r"超过\s*100\s*只",
)


class SkillDocTest(unittest.TestCase):
    def setUp(self):
        self.text = SKILL_MD.read_text(encoding="utf-8")

    def test_skill_md_is_finished_and_covers_all_commands(self):
        self.assertNotIn("施工中", self.text)
        self.assertNotIn("尚不可用", self.text)
        for cmd in ("selfcheck", "rules", "update", "scan", "check", "verdict", "recent", "track", "backtest"):
            self.assertIn(cmd, self.text, "说明书缺少子命令：" + cmd)

    def test_skill_md_covers_required_sections_and_red_lines(self):
        required = (
            "重点档", "参考档", "保留", "暂缓", "排除", "在等什么事", "大约哪天",
            "被大盘或行业拖累", "财报后被砸", "公司自身其他消息", "原因不明",
            "仅为筛选结果，不构成买卖建议", "只用规则", "不编", "查不到",
            "不会上网", "形态命中", "收盘", "FINNHUB_API_KEY", "MASSIVE_API_KEY",
            "STOCK_HUNTER_HOME", "普跌", "休市", "待核实", "未到期",
            "不在猎手范围", "scripts/hunter.py rules",
            "--settled-month", "到期结算", "catchup_scans", "真实交易日",
        )
        for needle in required:
            self.assertIn(needle, self.text, "说明书缺少必要说明：" + needle)

    def test_skill_md_does_not_hardcode_rule_thresholds(self):
        """说明书不复述 rules.json 里的具体阈值数字，统一引用 scripts/hunter.py rules。"""
        for pat in FORBIDDEN_THRESHOLDS:
            self.assertIsNone(re.search(pat, self.text), "说明书里硬编码了规则阈值：{}".format(pat))


class ExampleDocTest(unittest.TestCase):
    """T11：产品内通用定时播报接入示例检查。"""

    def test_daily_scan_cron_example_exists_and_is_generic(self):
        self.assertTrue(EXAMPLE_CRON_MD.is_file(), "缺少通用接入示例 examples/daily-scan-cron.md")
        text = EXAMPLE_CRON_MD.read_text(encoding="utf-8")
        for needle in (
            "SKILL.md", "selfcheck", "update", "scan", "verdict", "track", "rules",
            "STOCK_HUNTER_HOME", "FINNHUB_API_KEY", "MASSIVE_API_KEY",
            "market_closed", "重点档", "参考档", "仅为筛选结果，不构成买卖建议",
            "--settled-month", "catchup_scans", "补报",
        ):
            self.assertIn(needle, text, "通用接入示例缺少：" + needle)
        for pat in FORBIDDEN_THRESHOLDS:
            self.assertIsNone(re.search(pat, text), "产品示例里硬编码了规则阈值：{}".format(pat))


if __name__ == "__main__":
    unittest.main()
