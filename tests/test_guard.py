"""P0-6: which AI corrections may be applied without asking."""
import tempfile
import unittest
from pathlib import Path

import _env  # noqa: F401
from app.pinyin import toneless_pinyin
from app.proofread_guard import evaluate_refinement_guard
from app.storage import SessionStorage

HANDOUT = ["意外", "謙譲語"]
CASES = {
    "pending_confirm": [
        ("黑板上写的手帳要记住。", "黑板上写的手账要记住。"),
        ("这里的授受動詞很重要。", "这里的授受动词很重要。"),
        ("这个词读作会社。", "这个词读作公司。"),
        ("一共有三个用法。", "一共有五个用法。"),
        ("下午两点上课。", "下午三点上课。"),
        ("这个可以省略。", "这个否可以省略。"),
        ("老师说“三种说法”。", "老师说“四种说法”。"),
        ("今天学以外这个。", "今天学意外这个。"),  # handout term
        ("这个词是以外。", "这个词是意外。"),  # naming a word
        ("老师是对的，没有问题。", "老师十对的，没有问题。"),
        ("说一下「以外」的用法。", "说一下「意外」的用法。"),
        ("老师说\"以外\"。", "老师说\"意外\"。"),
        ("每天都要复习。", "没天都要复习。"),
        ("我们看 N5 的语法。", "我们看 N4 的语法。"),
        ("这个用法跟刚才的不一样。", "这个用法和刚才的不一样。"),
        ("駅で友達に合う予定です。", "駅で友達に会う予定です。"),
    ],
    "auto_apply": [
        ("今天讲自签语。", "今天讲自谦语。"),
        ("这里要注意祝词的用法。", "这里要注意助词的用法。"),
        ("他在公司工作。", "他再公司工作。"),
    ],
    "noop": [
        ("会社に行きます。", "会社に行きます"),
        ("这句话 是敬语。", "这句话是敬语。"),
    ],
}


class GuardTest(unittest.TestCase):
    def test_decisions(self):
        for expected, pairs in CASES.items():
            for orig, cand in pairs:
                with self.subTest(orig=orig, cand=cand):
                    got = evaluate_refinement_guard(orig, cand, handout_terms=HANDOUT)
                    self.assertEqual(got.decision, expected, got)

    def test_only_the_typo_is_replaced(self):
        got = evaluate_refinement_guard("今天讲自签语的用法", "今天讲,自谦语的用法。")
        self.assertEqual((got.decision, got.text), ("auto_apply", "今天讲自谦语的用法"))

    def test_pinyin(self):
        self.assertEqual(toneless_pinyin("签"), toneless_pinyin("谦"))
        self.assertNotEqual(toneless_pinyin("绿"), toneless_pinyin("路"))
        self.assertIsNone(toneless_pinyin("あ"))
        self.assertIsNone(toneless_pinyin("a"))


class UserDecisionTest(unittest.TestCase):
    """What the user rejected or wrote must not come back changed."""

    def setUp(self):
        self.storage = SessionStorage(Path(tempfile.mkdtemp()) / "s")

    def add(self, text):
        return self.storage.add_segment(start_sample=0, end_sample=1, start_sec=0, end_sec=1, text=text)["id"]

    def test_revert_is_final(self):
        seg = self.add("今天讲自签语。")
        self.assertEqual(self.storage.refine_segment(seg, "今天讲自谦语。")["text"], "今天讲自谦语。")
        self.assertEqual(self.storage.resolve_segment_refinement(seg, "revert")["text"], "今天讲自签语。")
        self.assertIsNone(self.storage.refine_segment(seg, "今天讲自谦语。"))
        self.assertEqual(self.storage.get_segments()[0]["text"], "今天讲自签语。")

    def test_dismiss_is_final(self):
        seg = self.add("一共有三个用法。")
        self.assertEqual(self.storage.refine_segment(seg, "一共有五个用法。")["status"], "refine_conflict")
        self.storage.resolve_segment_refinement(seg, "dismiss")
        self.assertIsNone(self.storage.refine_segment(seg, "一共有五个用法。"))
        self.assertEqual(self.storage.get_segments()[0]["status"], "final")

    def test_raw_text_is_kept(self):
        seg = self.add("今天讲自签语。")
        self.assertEqual(self.storage.refine_segment(seg, "今天讲自谦语。")["raw_text"], "今天讲自签语。")


if __name__ == "__main__":
    unittest.main()
