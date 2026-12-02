import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import envconf  # noqa: E402

P = envconf.TICKET_PREFIX


class TicketTagTest(unittest.TestCase):
    def test_bracket_and_paren_forms(self):
        rx = envconf.ticket_tag_rx(P + "-3139")
        self.assertTrue(re.search(rx, "[%s-3139] fix: a" % P))
        self.assertTrue(re.search(rx, "fix(%s-3139): b" % P))  # conventional commit

    def test_no_prefix_collision_or_bare_mention(self):
        rx = envconf.ticket_tag_rx(P + "-3139")
        self.assertFalse(re.search(rx, "fix(%s-31390): c" % P))
        self.assertFalse(re.search(rx, "[%s-313] d" % P))
        self.assertFalse(re.search(rx, "liên quan %s-3139" % P))

    def test_findall_tag_rx(self):
        s = "[{0}-1] a\nfeat({0}-22): b\nrevert({0}-3147): c\n{0}-9 d".format(P)
        self.assertEqual(re.findall(envconf.TICKET_TAG_RX, s), [P + "-1", P + "-22", P + "-3147"])


if __name__ == "__main__":
    unittest.main()
