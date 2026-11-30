"""for_tester: giữ mã commit khi là thành phần của câu, bỏ khi chỉ là chú thích (SOAR-3025: "(≥, hiện)")."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import op_autofix as af  # noqa: E402


class ForTesterHashTest(unittest.TestCase):
    def test_soar_3025_reason_keeps_hashes(self):
        text = ("Cần deploy lại Playbook (soar-flow web + api) lên server test từ master mới nhất "
                "(≥ 0d78bec2, hiện b03e2adc). Sau deploy kiểm nhanh.")
        out = af.for_tester(text)
        self.assertIn("(≥ `0d78bec2`, hiện `b03e2adc`)", out)

    def test_annotation_hash_dropped(self):
        self.assertEqual(af.for_tester("Đã sửa lỗi xoá bản nháp (a1b2c3d4)."), "Đã sửa lỗi xoá bản nháp.")
        self.assertEqual(af.for_tester("Đã sửa `a1b2c3d4e5f6a7b8` xong"), "Đã sửa xong")

    def test_reference_words_keep_and_shorten(self):
        out = af.for_tester("Lỗi có từ commit 0123456789abcdef0123456789abcdef01234567 trở đi")
        self.assertIn("commit `01234567` trở đi", out)
        self.assertIn("`ab12cd3`", af.for_tester("Server đang chạy bản ab12cd3"))
        self.assertIn("`ab12cd3`", af.for_tester("deploy >= ab12cd3"))

    def test_normal_words_untouched(self):
        self.assertEqual(af.for_tester("Bấm nút decade để xoá"), "Bấm nút decade để xoá")


if __name__ == "__main__":
    unittest.main()
