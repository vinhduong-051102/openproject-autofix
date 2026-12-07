"""agents.py: engine + mô hình theo bước, nhiều tài khoản Gemini (agy), dự phòng khi hết hạn mức, Gemini sửa code.

Chạy: python3 -m unittest discover -s tests   (trong thư mục op-watch; không gọi agy / Claude / OpenProject)
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import agents as AG  # noqa: E402
import op_autofix as af  # noqa: E402


def usage(gem=0.1, cla=0.1, login=True):
    return {"at": time.time(), "login": login, "error": "", "groups": [
        {"name": "Gemini Models", "five_hour": {"used": gem, "resetsAt": None}, "seven_day": {"used": gem, "resetsAt": None}},
        {"name": "Claude and GPT models", "five_hour": {"used": cla, "resetsAt": None},
         "seven_day": {"used": cla, "resetsAt": None}}]}


class StepsTest(unittest.TestCase):
    def test_defaults_follow_old_keys(self):
        st = AG.steps({"model": "opus", "gemini_enabled": True, "gemini_model": "gemini-4-hydrogen-high"},
                      {"qa_engine": "gemini", "qa_model": "gemini-4-hydrogen-medium"})
        self.assertEqual(st["fix"], {"engine": "claude", "model": "opus", "effort": "", "fallback": True})
        self.assertEqual(st["retest"]["engine"], "gemini")
        self.assertEqual(st["retest"]["model"], "gemini-4-hydrogen-high")
        self.assertEqual(st["qa"]["model"], "gemini-4-hydrogen-medium")

    def test_gemini_off_retest_claude(self):
        self.assertEqual(AG.steps({"gemini_enabled": False})["retest"]["engine"], "claude")

    def test_saved_override(self):
        st = AG.steps({"agent_steps": {"fix": {"engine": "gemini", "model": "claude-opus-5-5-high", "fallback": False}}})
        self.assertEqual(st["fix"], {"engine": "gemini", "model": "claude-opus-5-5-high", "effort": "", "fallback": False})

    def test_model_for_fallback_engine_uses_engine_default(self):
        acfg = {"model": "sonnet", "gemini_model": "gemini-x",
                "agent_steps": {"fix": {"engine": "gemini", "model": "gemini-y"}}}
        self.assertEqual(AG.model_for(acfg, "fix", "gemini"), "gemini-y")
        self.assertEqual(AG.model_for(acfg, "fix", "claude"), "sonnet")

    def test_validate(self):
        with self.assertRaises(ValueError):
            AG.validate_steps({"fix": {"engine": "gpt"}})
        with self.assertRaises(ValueError):
            AG.validate_steps({"fix": {"engine": "claude", "model": "a b; rm"}})
        with self.assertRaises(ValueError):
            AG.validate_steps({"deploy": {"engine": "claude"}})
        self.assertEqual(AG.validate_steps({"qa": {"engine": "gemini", "model": "gemini-4-neon-low", "fallback": 0}}),
                         {"qa": {"engine": "gemini", "model": "gemini-4-neon-low", "effort": "", "fallback": False}})
        self.assertEqual(AG.validate_steps({"fix": {"engine": "claude", "model": "opus", "effort": "xhigh"}})["fix"]["effort"],
                         "xhigh")
        with self.assertRaises(ValueError):
            AG.validate_steps({"fix": {"engine": "claude", "effort": "ultra"}})

    def test_effort_only_for_claude_primary(self):
        acfg = {"agent_steps": {"retest": {"engine": "claude", "effort": "high"},
                                "qa": {"engine": "gemini", "effort": "high"}}}
        self.assertEqual(AG.effort_for(acfg, "retest", "claude"), "high")
        self.assertEqual(AG.effort_for(acfg, "qa", "claude"), "")


class AccountsTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.acfg = {"gemini_accounts": [{"name": "Gmail phụ", "home": os.path.join(self.root, "h2")}]}

    def tearDown(self):
        shutil.rmtree(self.root)

    def save(self, acct, data):
        os.makedirs(os.path.join(self.root, ".usage"), exist_ok=True)
        with open(AG._usage_path(self.root, acct), "w") as f:
            json.dump(data, f)

    def test_accounts_and_env(self):
        accts = AG.accounts(self.acfg)
        self.assertEqual([a["slug"] for a in accts], ["default", "gmail-phu"])
        self.assertIsNone(AG.account_env(accts[0]))
        env = AG.account_env(accts[1], {"HOME": "/home/x", "XDG_CONFIG_HOME": "/home/x/.config", "PATH": "/bin"})
        self.assertEqual(env["HOME"], os.path.join(self.root, "h2"))
        self.assertIn("nonexistent", env["DBUS_SESSION_BUS_ADDRESS"])
        self.assertNotIn("XDG_CONFIG_HOME", env)
        self.assertEqual(AG.accounts(dict(self.acfg, gemini_default_account=False))[0]["slug"], "gmail-phu")

    def test_pick_least_used_per_group(self):
        a, b = AG.accounts(self.acfg)
        self.save(a, usage(gem=0.6, cla=0.1))
        self.save(b, usage(gem=0.2, cla=0.5))
        self.assertEqual(AG.pick_account(self.acfg, self.root, "gemini-4-neon-low", fresh=False)[0]["slug"], "gmail-phu")
        self.assertEqual(AG.pick_account(self.acfg, self.root, "claude-opus-5-5-high", fresh=False)[0]["slug"], "default")

    def test_full_exhausted_and_logged_out_skipped(self):
        a, b = AG.accounts(self.acfg)
        self.save(a, usage(gem=0.99))
        self.save(b, usage(gem=0.1, login=False))
        acct, why = AG.pick_account(self.acfg, self.root, "gemini-4-neon-low", fresh=False)
        self.assertIsNone(acct)
        self.assertIn("chưa đăng nhập", why)
        self.save(b, usage(gem=0.1))
        AG.mark_exhausted(self.root, b, "RESOURCE_EXHAUSTED", "gemini-4-neon-low")
        self.assertIsNone(AG.pick_account(self.acfg, self.root, "gemini-4-neon-low", fresh=False)[0])
        # hết hạn mức nhóm Gemini không chặn nhóm Claude/GPT
        self.assertEqual(AG.pick_account(self.acfg, self.root, "claude-sonnet-5-5-low", fresh=False)[0]["slug"],
                         "default")

    def test_stale_logged_out_is_rechecked(self):
        a, b = AG.accounts(self.acfg)
        old = usage(login=False)
        old["at"] = time.time() - 600
        self.save(a, old)
        self.save(b, usage(login=False))  # vừa đánh dấu: chưa hỏi lại
        with mock.patch.object(AG, "probe", return_value=usage()) as pr:
            acct, _ = AG.pick_account(self.acfg, self.root, "gemini-4-neon-low", fresh=False)
        self.assertEqual(acct["slug"], "default")
        self.assertEqual(pr.call_count, 1)

    def test_run_agy_rotates_on_quota(self):
        a, b = AG.accounts(self.acfg)
        self.save(a, usage(gem=0.1))
        self.save(b, usage(gem=0.3))
        seen = []

        def runner(env):
            seen.append((env or {}).get("HOME"))
            if len(seen) == 1:
                return "Error: status 429 RESOURCE_EXHAUSTED quota", "fail"
            return "", "ok"
        with mock.patch.object(AG, "USAGE_TTL", 10 ** 9):
            res, acct, why = AG.run_agy(self.acfg, self.root, "gemini-4-neon-low", runner)
        self.assertEqual((res, acct["slug"], why), ("ok", "gmail-phu", ""))
        self.assertIsNone(seen[0])  # tài khoản mặc định: môi trường hiện tại
        self.assertIn("default:gemini", AG.exhausted(self.root))

    def test_quota_hit_ignores_plain_text(self):
        self.assertFalse(AG.quota_hit("Đã sửa giới hạn rate limit của API đăng nhập"))
        self.assertTrue(AG.quota_hit("error: RESOURCE_EXHAUSTED: quota exceeded"))


class GeminiFixTest(unittest.TestCase):
    def test_settings_block_push_and_limit_writes(self):
        st = AG.fix_settings("/r/run", ["/r/run/fe"], ["/repo/fe"], ["Bash(npm run build*)", "Bash(mvn *)"])
        allow, deny = st["permissions"]["allow"], st["permissions"]["deny"]
        self.assertIn("write_file(/r/run)", allow)
        self.assertNotIn("write_file(/repo/fe)", allow)
        self.assertIn("write_file(/repo/fe)", deny)
        self.assertIn("command(git -C /r/run/fe commit)", allow)
        self.assertIn("command(npm run build)", allow)
        self.assertIn("command(mvn)", allow)
        self.assertNotIn("command(git)", allow)  # git -c …/push lọt qua quy tắc rộng
        for c in ("command(git push)", "command(git -C /r/run/fe push)", "command(curl)", "command(rm)"):
            self.assertIn(c, deny)

    def test_no_push_env(self):
        with mock.patch.object(AG.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="origin\nupstream\n")
            env = AG.no_push_env({"PATH": "/bin"}, ["/r/run/fe"])
        keys = {env["GIT_CONFIG_KEY_%d" % i]: env["GIT_CONFIG_VALUE_%d" % i] for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertTrue(keys["remote.origin.pushurl"].startswith("/nonexistent"))
        self.assertIn("remote.upstream.pushurl", keys)

    def test_event_converter(self):
        c = AG.EventConverter()
        su = lambda **k: {"event": "step_update", "step_update": k}  # noqa: E731
        self.assertEqual(c.feed(su(step_index=1, state="ACTIVE", step_type="agent_response", text_delta="Đang ")), [])
        out = c.feed(su(step_index=1, state="DONE", step_type="agent_response", text_delta="đọc"))
        self.assertEqual(out[0]["message"]["content"][0], {"type": "text", "text": "Đang đọc"})
        out = c.feed(su(step_index=2, state="ACTIVE", step_type="tool", tool_name="read_file",
                        tool_info={"name": "read_file", "parameters": {"Path": "/r/run/ticket/ticket.md"}}))
        self.assertEqual(out[0]["message"]["content"][0]["input"], {"file_path": "/r/run/ticket/ticket.md"})
        self.assertEqual(out[0]["message"]["content"][0]["name"], "Read")
        self.assertEqual(c.feed(su(step_index=2, state="DONE", step_type="tool", tool_name="read_file",
                                   tool_info={"output": "1 lines"})), [])
        out = c.feed(su(step_index=3, state="ACTIVE", step_type="tool", tool_name="run_command",
                        tool_info={"parameters": {"CommandLine": "git -C /r/run/fe status"}}))
        self.assertEqual(out[0]["message"]["content"][0], {"type": "tool_use", "name": "Bash",
                                                           "input": {"command": "git -C /r/run/fe status"}})
        res = c.feed({"event": "result", "result": {"status": "SUCCESS", "response": "xong"}})[0]
        self.assertFalse(res["is_error"])
        # Sự kiện dạng Claude đọc được bằng read_events / describe của op_autofix
        tmp = tempfile.mkdtemp()
        try:
            p = os.path.join(tmp, "claude.jsonl")
            with open(p, "w") as f:
                f.write(json.dumps(out[0]) + "\n" + json.dumps(res) + "\n")
            self.assertEqual(len(list(af.read_events(p))), 2)
        finally:
            shutil.rmtree(tmp)


class RetestDispatchTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.run_dir)

    def acfg(self, **steps):
        return {"root": self.run_dir, "gemini_enabled": True, "gemini_model": "g", "model": "",
                "agent_steps": {"retest": steps} if steps else {}}

    def test_gemini_quota_falls_back_to_claude(self):
        with mock.patch.object(af, "agy_review", return_value=("", "Gemini không trả kết luận: x", "Gemini hết hạn mức")), \
                mock.patch.object(af, "claude_review", return_value=("ĐẠT", "KẾT LUẬN: ĐẠT\nok", "")) as cr:
            v, text = af.gemini_review(self.acfg(engine="gemini", fallback=True), self.run_dir, [])
        self.assertEqual(v, "ĐẠT")
        cr.assert_called_once()
        self.assertIn("đã test lại bằng Claude", text)
        with open(os.path.join(self.run_dir, "gemini.md")) as f:
            self.assertTrue(f.read().startswith("KẾT LUẬN: ĐẠT"))

    def test_no_fallback_or_other_error_keeps_engine(self):
        with mock.patch.object(af, "agy_review", return_value=("", "Gemini không trả kết luận: y", "Gemini quá thời gian")), \
                mock.patch.object(af, "claude_review") as cr:
            v, _ = af.gemini_review(self.acfg(engine="gemini", fallback=True), self.run_dir, [])
            self.assertEqual(v, "")
            cr.assert_not_called()  # lỗi không do hạn mức → không đổi engine
            af.gemini_review(self.acfg(engine="gemini", fallback=False), self.run_dir, [])
            cr.assert_not_called()

    def test_claude_engine_no_plan_falls_back_to_gemini(self):
        with mock.patch.object(af, "claude_review", return_value=("", "Gemini không trả kết luận: z",
                                                                  "không có gói Claude dùng được (hết)")), \
                mock.patch.object(af, "agy_review", return_value=("KHÔNG ĐẠT", "KẾT LUẬN: KHÔNG ĐẠT", "")) as ar:
            v, _ = af.gemini_review(self.acfg(engine="claude", fallback=True), self.run_dir, [])
        self.assertEqual(v, "KHÔNG ĐẠT")
        ar.assert_called_once()

    def test_retest_enabled(self):
        self.assertTrue(af.retest_enabled({"gemini_enabled": True}))
        self.assertFalse(af.retest_enabled({"gemini_enabled": False}))
        self.assertTrue(af.retest_enabled({"gemini_enabled": False, "agent_steps": {"retest": {"engine": "claude"}}}))


if __name__ == "__main__":
    unittest.main()
