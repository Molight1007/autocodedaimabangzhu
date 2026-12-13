"""题库分类：迁移、权限、100 题上限、按库唯一。

这些用例守的是四条真实规则：
1. 老库升级（无 bank_id）重建后行数一条不少，全部归到默认题库；
2. 普通用户不能新建题库、不能删永久库的题；
3. 默认题库超过上限自动删最早入库的，永久库永不自动删；
4. 同一道题可以分别在两个库各存一份（唯一约束按库算）。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from autocode.app import banks
from autocode.app.prep_models import RefArtifact
from autocode.app.prep_store import PrepStore
from autocode.app.problems_admin import delete_problem, trim_to_cap
from autocode.store.db import Database


class BankTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "banks.db")
        self.db.init_schema()
        self.store = PrepStore(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def add_problem(self, title: str, bank_id: int = 1, statement: str = "") -> int:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO problems(bank_id, title, statement_md, status)"
                " VALUES(?, ?, ?, 'draft')",
                (bank_id, title, statement or f"stmt-{title}"),
            )
            return int(cursor.lastrowid)


class TestDefaultBank(BankTestBase):
    def test_default_bank_exists_and_is_temp(self) -> None:
        bank = banks.get(self.db, banks.DEFAULT_ID)
        self.assertIsNotNone(bank)
        self.assertEqual(bank["kind"], banks.KIND_TEMP)
        self.assertFalse(banks.is_permanent(bank))
        self.assertEqual(banks.cap_of(bank), banks.cap_setting())

    def test_temp_bank_manageable_by_any_role(self) -> None:
        bank = banks.get(self.db, banks.DEFAULT_ID)
        self.assertTrue(banks.can_manage(bank, "user"))
        self.assertTrue(banks.can_manage(bank, "admin"))


class TestPermanentBank(BankTestBase):
    def test_create_returns_permanent_and_unlimited(self) -> None:
        result = banks.create(self.db, "历年真题", user="mhy")
        self.assertTrue(result["ok"])
        bank = banks.get(self.db, result["bank"]["id"])
        self.assertTrue(banks.is_permanent(bank))
        self.assertEqual(banks.cap_of(bank), 0)
        self.assertEqual(bank["created_by"], "mhy")

    def test_duplicate_name_rejected(self) -> None:
        self.assertTrue(banks.create(self.db, "真题")["ok"])
        again = banks.create(self.db, "真题")
        self.assertIn("已经有", again["error"])

    def test_reserved_default_name_rejected(self) -> None:
        self.assertIn("内置题库名", banks.create(self.db, banks.DEFAULT_NAME)["error"])

    def test_blank_name_rejected(self) -> None:
        self.assertIn("不能为空", banks.create(self.db, "   ")["error"])

    def test_normal_user_cannot_manage_permanent(self) -> None:
        bank_id = banks.create(self.db, "只读库")["bank"]["id"]
        bank = banks.get(self.db, bank_id)
        self.assertFalse(banks.can_manage(bank, "user"))
        self.assertTrue(banks.can_manage(bank, "admin"))

    def test_delete_in_permanent_requires_admin(self) -> None:
        bank_id = banks.create(self.db, "只读库")["bank"]["id"]
        pid = self.add_problem("t", bank_id=bank_id)
        denied = delete_problem(pid, db=self.db, role="user")
        self.assertEqual(denied.get("code"), "FORBIDDEN")
        self.assertIsNotNone(self.db.query_one("SELECT id FROM problems WHERE id=?", (pid,)))
        self.assertTrue(delete_problem(pid, db=self.db, role="admin")["ok"])


class TestCap(BankTestBase):
    def test_temp_bank_trims_oldest(self) -> None:
        ids = [self.add_problem(f"p{i}") for i in range(5)]
        removed = trim_to_cap(banks.DEFAULT_ID, db=self.db, cap=3)
        self.assertEqual(removed, 2)
        left = [int(r["id"]) for r in self.db.query_all("SELECT id FROM problems ORDER BY id")]
        self.assertEqual(left, ids[2:])

    def test_permanent_bank_never_trims(self) -> None:
        bank_id = banks.create(self.db, "永久")["bank"]["id"]
        for i in range(5):
            self.add_problem(f"p{i}", bank_id=bank_id)
        self.assertEqual(trim_to_cap(bank_id, db=self.db, cap=2), 0)
        self.assertEqual(
            int(self.db.query_scalar("SELECT COUNT(*) FROM problems WHERE bank_id=?", (bank_id,), 0)),
            5,
        )

    def test_preparing_problem_not_trimmed(self) -> None:
        first = self.add_problem("old")
        with self.db.transaction() as conn:
            conn.execute("UPDATE problems SET status='preparing' WHERE id=?", (first,))
        self.add_problem("new1")
        self.add_problem("new2")
        removed = trim_to_cap(banks.DEFAULT_ID, db=self.db, cap=2)
        # 生成中的题不动，只删剩下最早的那道
        self.assertEqual(removed, 1)
        self.assertIsNotNone(
            self.db.query_one("SELECT id FROM problems WHERE id=?", (first,))
        )


class TestUniquePerBank(BankTestBase):
    def test_same_statement_allowed_in_two_banks(self) -> None:
        bank_id = banks.create(self.db, "副本库")["bank"]["id"]
        self.add_problem("同题", bank_id=1, statement="同一个题面内容")
        # 不同库：允许
        second = self.add_problem("同题", bank_id=bank_id, statement="同一个题面内容")
        self.assertGreater(second, 0)
        # 同库：仍要判重
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_problem("同题2", bank_id=1, statement="同一个题面内容")


class TestMigration(BankTestBase):
    def test_old_schema_is_rebuilt_without_data_loss(self) -> None:
        """模拟 v11 老库：problems 没有 bank_id、唯一约束是全局的。"""
        path = Path(self._tmp.name) / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE problems (
              id INTEGER PRIMARY KEY,
              title TEXT NOT NULL,
              source TEXT,
              source_id TEXT,
              statement_md TEXT NOT NULL,
              statement_key TEXT GENERATED ALWAYS AS (substr(statement_md, 1, 500)) STORED,
              spec_json TEXT,
              tags_json TEXT,
              tier TEXT,
              status TEXT NOT NULL DEFAULT 'draft',
              failed_stage TEXT,
              lang_available TEXT,
              analysis_json TEXT,
              data_plan_json TEXT,
              artifact_version INTEGER,
              algorithm_tags TEXT,
              repair_json TEXT,
              created_at TEXT,
              updated_at TEXT,
              UNIQUE(statement_key)
            );
            CREATE TABLE problem_figures (
              id INTEGER PRIMARY KEY,
              problem_id INTEGER NOT NULL,
              label TEXT NOT NULL,
              page INTEGER NOT NULL,
              bbox_json TEXT NOT NULL,
              path TEXT NOT NULL,
              kind TEXT,
              width REAL,
              height REAL,
              after_line INTEGER DEFAULT 0,
              after_text TEXT NOT NULL DEFAULT '',
              ordinal INTEGER NOT NULL DEFAULT 1,
              inner_text TEXT NOT NULL DEFAULT '',
              created_at TEXT,
              UNIQUE(problem_id, label),
              FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
            );
            INSERT INTO problems(id, title, statement_md, status) VALUES
              (1, 'a', '题面一', 'prepared'),
              (2, 'b', '题面二', 'draft');
            INSERT INTO problem_figures(problem_id, label, page, bbox_json, path)
              VALUES(1, 'fig_1', 1, '[0,0,10,10]', 'x.png');
            """
        )
        conn.commit()
        conn.close()

        db = Database(path)
        db.init_schema()
        try:
            self.assertEqual(int(db.query_scalar("SELECT COUNT(*) FROM problems", (), 0)), 2)
            rows = db.query_all("SELECT id, bank_id FROM problems ORDER BY id")
            self.assertEqual([(int(r["id"]), int(r["bank_id"])) for r in rows], [(1, 1), (2, 1)])
            self.assertEqual(
                int(db.query_scalar("SELECT COUNT(*) FROM problem_figures", (), 0)), 1
            )
            sql = str(
                db.query_scalar("SELECT sql FROM sqlite_master WHERE name='problems'", (), "")
            )
            self.assertIn("bank_id", sql)
            self.assertIn("UNIQUE(bank_id, statement_key)", sql)
            # 幂等：再升级一次不该出错、也不该又建一张表
            db.init_schema()
            self.assertEqual(int(db.query_scalar("SELECT COUNT(*) FROM problems", (), 0)), 2)
        finally:
            db.close()


class TestRoleFromCredentials(unittest.TestCase):
    def test_role_suffix_and_default(self) -> None:
        from autocode.web import auth

        old = os.environ.get("AUTOCODE_FULL_CREDENTIALS")
        os.environ["AUTOCODE_FULL_CREDENTIALS"] = "mhy:pw,stu:pw2:user,bad:pw3:boss"
        try:
            table = auth._credentials()
            self.assertEqual(table["mhy"][1], auth.ROLE_ADMIN)
            self.assertEqual(table["stu"][1], auth.ROLE_USER)
            # 写错角色按管理员，不静默降级成普通用户（否则管理员会突然建不了库）
            self.assertEqual(table["bad"][1], auth.ROLE_ADMIN)
        finally:
            if old is None:
                os.environ.pop("AUTOCODE_FULL_CREDENTIALS", None)
            else:
                os.environ["AUTOCODE_FULL_CREDENTIALS"] = old


class _FakeHandler:
    def __init__(self, cookie: str) -> None:
        self.headers = {"Cookie": cookie}


class TestSessionIdentity(unittest.TestCase):
    def setUp(self) -> None:
        from autocode.web import auth

        self.auth = auth
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("AUTOCODE_FULL_CREDENTIALS")
        os.environ["AUTOCODE_FULL_CREDENTIALS"] = "mhy:pw,stu:pw2:user"
        auth.bind_token_dir(Path(self._tmp.name))

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("AUTOCODE_FULL_CREDENTIALS", None)
        else:
            os.environ["AUTOCODE_FULL_CREDENTIALS"] = self._old
        self._tmp.cleanup()

    def test_signed_cookie_carries_role(self) -> None:
        value = self.auth.issue("stu")
        user, role = self.auth.identity(_FakeHandler(f"acf_session={value}"))
        self.assertEqual((user, role), ("stu", self.auth.ROLE_USER))

    def test_forged_cookie_rejected(self) -> None:
        forged = self.auth.issue("mhy")[:-4] + "0000"
        self.assertEqual(self.auth.identity(_FakeHandler(f"acf_session={forged}")), ("", ""))

    def test_legacy_token_cookie_still_accepted_as_admin(self) -> None:
        user, role = self.auth.identity(
            _FakeHandler(f"acf_session={self.auth.token_value()}")
        )
        self.assertEqual((user, role), ("", self.auth.ROLE_ADMIN))


if __name__ == "__main__":
    unittest.main()
