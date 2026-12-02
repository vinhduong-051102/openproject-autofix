import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import deploy_qa as d  # noqa: E402


class TransientTest(unittest.TestCase):
    def test_200_body_with_error_words_is_not_transient(self):
        # SOAR-3004: /api/v1/healthchecks/alerts trả 200, thân liệt kê lỗi SMTP "Connection refused / timed out"
        out = 'HTTP 200\nContent-Type: application/json\n\n{"data":[{"message":"smtp: Connection refused / timed out"}]}'
        self.assertFalse(d.is_transient(out))

    def test_gateway_errors_are_transient(self):
        self.assertTrue(d.is_transient("HTTP 502\n\nBad Gateway"))
        self.assertTrue(d.is_transient("HTTP 503\n"))

    def test_500_is_not_transient(self):
        self.assertFalse(d.is_transient('HTTP 500\n\n{"status":500}'))

    def test_no_status_line_connection_errors(self):
        self.assertTrue(d.is_transient("curl: (7) Failed to connect: Connection refused"))
        self.assertTrue(d.is_transient("HẾT THỜI GIAN (120s) timed out"))
        self.assertFalse(d.is_transient("some other text"))


class SoarCallTransientTest(unittest.TestCase):
    """Request lỗi 502 lặp lại trong khi server vẫn sống: trả lỗi cho Gemini, không huỷ cả lượt QA."""

    def _run(self, alive):
        dcfg = {"server_retry_minutes": 0}
        orig = (d.subprocess.run, d.api_alive, d.be_api_precheck, d._regen_code)
        class R:
            stdout = "HTTP 502\n\nBad Gateway"
        d.subprocess.run = lambda *a, **k: R()
        d.api_alive = lambda c: alive
        d.be_api_precheck = lambda *a, **k: None
        d._regen_code = lambda *a, **k: None
        try:
            return d.soar_call("/tmp", {"method": "GET", "target": "https://x/sv-playbook/api/v1/flags"}, dcfg)
        finally:
            d.subprocess.run, d.api_alive, d.be_api_precheck, d._regen_code = orig

    def test_alive_server_returns_error_to_model(self):
        out = self._run(True)
        self.assertIn("HTTP 502", out)
        self.assertIn("server SOAR vẫn phản hồi", out)

    def test_dead_server_still_stops_run(self):
        with self.assertRaises(d.ServerChanged):
            self._run(False)


if __name__ == "__main__":
    unittest.main()
