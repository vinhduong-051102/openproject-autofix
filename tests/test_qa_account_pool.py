import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import envconf  # noqa: E402
import deploy_qa  # noqa: E402
import soar_api  # noqa: E402


class QaAccountPoolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.patch = mock.patch.object(envconf, "CACHE_DIR", self.tmp)
        self.patch.start()
        self.dcfg = {"accounts": {"a1": {"password": "x"}, "a2": {"password": "y"}},
                     "qa_account_pool": ["a1", "a2", "khong_co"]}

    def tearDown(self):
        self.patch.stop()

    def test_parallel_runs_get_distinct_accounts(self):
        n1, l1 = deploy_qa.acquire_qa_account(self.dcfg, wait_s=0)
        n2, l2 = deploy_qa.acquire_qa_account(self.dcfg, wait_s=0)
        self.assertEqual({n1, n2}, {"a1", "a2"})
        # hết chỗ: dùng chung tài khoản đầu, không khoá
        n3, l3 = deploy_qa.acquire_qa_account(self.dcfg, wait_s=0)
        self.assertEqual((n3, l3), ("a1", None))
        l1.close()
        n4, l4 = deploy_qa.acquire_qa_account(self.dcfg, wait_s=0)
        self.assertEqual(n4, "a1")
        l2.close()
        l4.close()

    def test_no_pool(self):
        self.assertEqual(deploy_qa.acquire_qa_account({"accounts": {}}, wait_s=0), ("", None))

    def test_soar_api_default_from_env(self):
        cfg = {"accounts": {"a1": {"password": "x"}, "a2": {"password": "y"}}, "default_account": "a1"}
        with mock.patch.dict(os.environ, {"SOAR_QA_ACCOUNT": "a2"}):
            self.assertEqual(soar_api.credentials(cfg, None), ("a2", "y"))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SOAR_QA_ACCOUNT", None)
            self.assertEqual(soar_api.credentials(cfg, None), ("a1", "x"))


if __name__ == "__main__":
    unittest.main()
