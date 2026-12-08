"""存储隔离、并发锁、ID 防碰撞、schema 损坏退出码 2、参数位置与导出安全回归测试。"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
from jrnlib import cli, store


class TestStoreAndCLI(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="tj-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_home_and_json_work_before_or_after_subcommand_and_reject_empty_home(self):
        # 回归 P0-4：--home / --json 放在子命令前或后均可；--home "" / "   " 必须报错退出码 3
        h = str(self.tmp_dir)
        for argv in (
            ["list", "--home", h, "--json"],
            ["--json", "list", "--home", h],
            ["--home", h, "list", "--json"],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(argv)
            self.assertEqual(rc, 0, "合法位置应成功: {}".format(argv))
            self.assertTrue(json.loads(buf.getvalue())["ok"])

        for bad_home in ("", "   ", str(store.SKILL_ROOT / "leak-dir")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["list", "--home", bad_home, "--json"])
            self.assertEqual(rc, cli.EXIT_INPUT_ERR, "非法 --home 应返回 3: {!r}".format(bad_home))
            self.assertFalse(json.loads(buf.getvalue())["ok"])

    def test_next_seq_corruption_or_bool_never_causes_id_collision(self):
        # 回归 P0-3：已有 TJ-20261201-0005 时，即使 next_seq 被篡改为 1 或 true，新单也必须从 0006 递增
        h = str(self.tmp_dir)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main([
                "open", "DEMO", "--asset", "stock", "--qty", "10", "--price", "100",
                "--thesis", "逻辑", "--invalidation", "跌破90", "--date", "2026-12-01",
                "--home", h, "--json",
            ])
        self.assertEqual(rc, 0)
        # 手工改写主文件模拟旧序号 0005 且 next_seq=True（bool）
        p = self.tmp_dir / store.LEDGER_FILENAME
        data = json.loads(p.read_text(encoding="utf-8"))
        data["trades"][0]["id"] = "TJ-20261201-0005"
        data["next_seq"] = True
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli.main([
                "open", "ALPHA", "--asset", "stock", "--qty", "5", "--price", "50",
                "--thesis", "逻辑2", "--invalidation", "跌破45", "--date", "2026-12-01",
                "--home", h, "--json",
            ])
        self.assertEqual(rc2, 0)
        new_id = json.loads(buf2.getvalue())["trade"]["id"]
        self.assertEqual(new_id, "TJ-20261201-0006")

    def test_corrupted_schema_or_json_returns_exit_2(self):
        # 回归 P0-3：JSON 损坏或记录缺核心字段均返回 EXIT_STORE_ERR (2) 而非 3
        p = self.tmp_dir / store.LEDGER_FILENAME
        p.write_text("{corrupted json", encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["stats", "--home", str(self.tmp_dir), "--json"])
        self.assertEqual(rc, cli.EXIT_STORE_ERR)

        # 结构缺必填字段
        p.write_text(json.dumps({"schema_version": 1, "next_seq": 2, "trades": [{"id": "TJ-20261201-0001"}]}), encoding="utf-8")
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli.main(["list", "--home", str(self.tmp_dir), "--json"])
        self.assertEqual(rc2, cli.EXIT_STORE_ERR)

    def test_export_safety_force_guard_and_end_to_end_selfcheck(self):
        h = str(self.tmp_dir)
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = cli.main([
                "open", "DEMO", "--asset", "call", "--qty", "1", "--price", "10.0",
                "--expiry", "2027-06-18", "--strike", "100", "--target-gain", "80%",
                "--thesis", "示例开仓逻辑", "--invalidation", "跌破示例支撑 90",
                "--date", "2026-12-01", "--home", h, "--json",
            ])
        self.assertEqual(rc1, 0)
        tid = json.loads(buf1.getvalue())["trade"]["id"]

        # 二次写入自动生成原子 .bak
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli.main(["note", tid, "--text", "持仓跟踪笔记", "--home", h, "--json"])
        self.assertEqual(rc2, 0)
        self.assertTrue((self.tmp_dir / store.BACKUP_FILENAME).is_file())

        # 导出到独立外部目录：验证不篡改外部父目录权限（保持 0o755），且导出文件收敛为 0o600
        ext_dir = self.tmp_dir / "ext-0755"
        ext_dir.mkdir()
        os.chmod(ext_dir, 0o755)
        exp_path = ext_dir / "exported.json"
        for bad_out in ("", str(self.tmp_dir), str(store.SKILL_ROOT / "leak.json"), str(self.tmp_dir / store.LEDGER_FILENAME), str(self.tmp_dir / store.LOCK_FILENAME)):
            b = io.StringIO()
            with redirect_stdout(b):
                r = cli.main(["export", "--output", bad_out, "--home", h, "--json"])
            self.assertEqual(r, cli.EXIT_INPUT_ERR)

        b_ok = io.StringIO()
        with redirect_stdout(b_ok):
            self.assertEqual(cli.main(["export", "--output", str(exp_path), "--home", h, "--json"]), 0)
        self.assertEqual(ext_dir.stat().st_mode & 0o777, 0o755)
        self.assertEqual(exp_path.stat().st_mode & 0o777, 0o600)
        # 已存在未加 --force 拒覆盖
        b_dup = io.StringIO()
        with redirect_stdout(b_dup):
            self.assertEqual(cli.main(["export", "--output", str(exp_path), "--home", h, "--json"]), cli.EXIT_INPUT_ERR)
        # 加 --force 允许覆盖
        b_force = io.StringIO()
        with redirect_stdout(b_force):
            self.assertEqual(cli.main(["export", "--output", str(exp_path), "--force", "--home", h, "--json"]), 0)

        b_sc = io.StringIO()
        with redirect_stdout(b_sc):
            self.assertEqual(cli.main(["selfcheck", "--json"]), 0)
            self.assertTrue(json.loads(b_sc.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
