import unittest

from wechat_native.splitter import split_text


class SplitTextTests(unittest.TestCase):
    def check_parts(self, text, limit):
        parts = split_text(text, limit)
        self.assertEqual("".join(parts), text)
        for part in parts:
            self.assertTrue(part.strip())
            self.assertLessEqual(len(part.encode("utf-16-le")) // 2, min(limit, 8000))
        return parts

    def test_short_text_preserves_whitespace(self):
        self.assertEqual(split_text("  你好\r\n  "), ["  你好\r\n  "])
        self.assertEqual(split_text(""), [])
        self.assertEqual(split_text(" \n\t\u3000"), [])

    def test_defaults_and_phone_limit(self):
        self.assertEqual(split_text("你" * 1798 + "🦊。"), ["你" * 1798 + "🦊", "。"])
        self.assertEqual(self.check_parts("好" * 8001, 12000), ["好" * 8000, "好"])

    def test_paragraph_sentence_and_space(self):
        for first, second in [
            ("第一段\r\n\r\n", "第二段\n内容"),
            ("到了。", "窗外下起小雨。"),
            ("hello ", "world"),
        ]:
            limit = max(len(first), len(second)) + 1
            self.assertEqual(self.check_parts(first + second, limit), [first, second])

    def test_fitting_code_block_gets_own_part(self):
        for block in [
            "```py\nprint(1)\n```\n",
            "  ~~~~js\n~~~\n  ~~~~~\n",
            "````\n```\n````\n",
        ]:
            before, after = "说明如下\n\n", "这里是后文。"
            self.assertEqual(self.check_parts(before + block + after, len(block) + 1),
                             [before, block, after])

    def test_block_fits_without_trailing_newline(self):
        block = "```\nx\n```"
        self.assertEqual(self.check_parts(block + "\r\n后文", len(block)),
                         [block, "\r\n后文"])

    def test_oversized_block_prefers_lines(self):
        block = "```py\nabc()\nxyz()\n```"
        self.assertEqual(self.check_parts(block, 12),
                         ["```py\nabc()\n", "xyz()\n```"])

    def test_extreme_line_and_unclosed_code_fence(self):
        text = "开头\n~~~txt\n" + "文字🤖" * 4096 + "\r\n末行"
        parts = self.check_parts(text, 83)
        self.assertGreater(len(parts), 100)
        self.assertEqual(split_text(text, 83), parts)

    def test_clusters_and_crlf(self):
        for cluster in ["👩🏽‍💻", "🇨🇳", "👨‍👩‍👧‍👦", "e\u0301", "✈️", "7️⃣"]:
            with self.subTest(cluster=cluster):
                units = len(cluster.encode("utf-16-le")) // 2
                self.assertEqual(self.check_parts("a" + cluster + "b", units),
                                 ["a", cluster, "b"])
        self.assertEqual(self.check_parts("A\r\nBC", 3), ["A\r\n", "BC"])

    def test_reserve_room_for_trailing_whitespace(self):
        self.assertEqual(self.check_parts("abcdef   ", 4), ["abcd", "e", "f   "])
        self.assertEqual(self.check_parts("x      y", 4), ["x   ", "   y"])

    def test_impossible_input_is_rejected_before_delivery(self):
        for text, limit in [
            ("x       y", 4), ("🧑🏽‍🎨", 2), ("坏\ud800", 10),
            ("text", 0), ("text", -1), ("text", 1.5), ("text", True),
        ]:
            with self.subTest(text=text, limit=limit):
                with self.assertRaises(ValueError):
                    split_text(text, limit)
