"""envconf: tiến trình con đọc lại .env (khoá do .env đặt ở tiến trình cha không được coi là biến môi trường thật)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import envconf  # noqa: E402


class LoadDotenv(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, ".env")

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_child_rereads_changed_dotenv(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.write("GEMINI_MODEL=old\nQA_MODEL=qa-old\n")
            envconf.load_dotenv(self.path)  # tiến trình cha (service) lúc khởi động
            self.assertEqual(os.environ["GEMINI_MODEL"], "old")
            self.write("GEMINI_MODEL=new\n")  # sửa .env: đổi 1 khoá, bỏ 1 khoá
            child_env = dict(os.environ)  # lượt con thừa hưởng môi trường của cha
            with mock.patch.dict(os.environ, child_env, clear=True):
                envconf.load_dotenv(self.path)
                self.assertEqual(os.environ["GEMINI_MODEL"], "new")
                self.assertNotIn("QA_MODEL", os.environ)
                self.assertEqual(os.environ[envconf.DOTENV_MARK], "GEMINI_MODEL")

    def test_real_env_still_wins(self):
        with mock.patch.dict(os.environ, {"GEMINI_MODEL": "from-shell"}, clear=True):
            self.write("GEMINI_MODEL=from-file\nOTHER=x\n")
            envconf.load_dotenv(self.path)
            self.assertEqual(os.environ["GEMINI_MODEL"], "from-shell")
            child_env = dict(os.environ)
            with mock.patch.dict(os.environ, child_env, clear=True):
                envconf.load_dotenv(self.path)
                self.assertEqual(os.environ["GEMINI_MODEL"], "from-shell")
                self.assertEqual(os.environ["OTHER"], "x")


if __name__ == "__main__":
    unittest.main()
