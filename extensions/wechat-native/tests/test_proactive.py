"""No network calls. Exercise direct GUI sends, immutable snapshots and private approval."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wechat_native import proactive as p, dispatch
from wechat_native.core import addressing
from wechat_native.outbound import Spool

OWNER = "wxid_owner"
BINDING = {"ledger_id": "lab", "account_id": "bound", "installation_id": "i", "binding_epoch": 3}


def entry(wxid, name, remark="", friend=True):
    return {"target": {"type": "room" if wxid.endswith("@chatroom") else "contact", "id": wxid},
            "nickname": name, "remark": remark, "is_friend": friend}


def code_from(result):
    return re.search(r"(?:确认|选择)发送 ([a-f0-9]{8})", result["message"])[1]


class ProactiveTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        (self.home / "workspace").mkdir(parents=True)
        self.contacts = [entry("wxid_owner", "主人"), entry("wxid_li", "小李", "技术一组"),
                         entry("wxid_zhang1", "小张", "张甲"), entry("wxid_zhang2", "小张", "张乙"),
                         entry("555@chatroom", "日报群", friend=False), entry("stranger", "陌生人", friend=False)]

        def directory_page(q, cursor, limit):
            rows = [row for row in self.contacts if any(q in field for field in (
                row["nickname"], row["remark"], row["target"]["id"]))]
            i = int(cursor or 0)
            page = {"items": rows[i:i+1]}
            if i + 1 < len(rows):
                page["next_cursor"] = str(i+1)
            return page

        self.service = SimpleNamespace(phone=SimpleNamespace(binding=BINDING.copy(), contacts=directory_page),
                                      root=self.root, spool=Spool(self.root),
                                      profiles=SimpleNamespace(path=lambda _: self.home))
        self.owner = self.enterContext(patch.object(dispatch, "owner_id", return_value=OWNER))
        self.scope = self.enterContext(patch.dict("os.environ", {"WN_DELIVERY_SCOPE": "confirmed"}))
        self.dispatch = dispatch.deliver
        self.send = self.enterContext(patch.object(dispatch, "deliver", return_value={"state": "sent", "sent": 1}))
        self.base = p.Actor("owner_dm", OWNER, self.root.name, "a"*48, "用微信给小李发消息：午饭", BINDING, lambda: True)

    def request(self, words=None, turn="a", *, source=None, session=None, args=None):
        actor = replace(self.base, words=words or self.base.words, turn=turn*48, source=source or self.base.source,
                        session=session or self.root.name)
        return p._run(self.service, actor, args if args is not None else dict(action="send", target="小李", text="午饭"))

    def test_search_alias_room_id_only_friends(self):
        for query, wxid in [("技术一组", "wxid_li"), ("日报群", "555@chatroom"), ("wxid_li", "wxid_li")]:
            result = self.request("帮我查一下微信通讯录里的" + query, args={"action": "search", "target": query})
            self.assertEqual([item["id"] for item in result["items"]], [wxid])
        self.assertEqual(p.lookup(self.service, "陌生人"), [])
        self.send.assert_not_called()

    def test_followup_can_search_and_propose_a_recipient_from_context(self):
        for turn, action, words in [("a", "search", "帮我查一下微信通讯录里的小李"),
                                    ("b", "search", "再查一下他的微信"),
                                    ("c", "send", "给他发个消息：午饭")]:
            result = self.request(words, turn, args=dict(action=action, target="小李",
                                  **({"text": "午饭"} if action == "send" else {})))
            self.send.assert_not_called()
            self.assertIn("wxid_li", result["message"])
            self.assertEqual(result["state"], "contacts" if action == "search" else "pending")
        reply = self.request("确认发送 " + code_from(result), "d")
        self.assertEqual(reply["state"], "sent")
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.kwargs["target"], "wxid_li")
        self.assertEqual(self.send.call_args.kwargs["event_id"], "c" * 48)

    def test_followup_preserves_directory_rules_for_names_ids_and_groups(self):
        for turn, target, words, state, display in [
            ("a", "技术一组", "帮我给他发个消息", "pending", "wxid_li"),
            ("b", "555@chatroom", "给那个群发个消息", "pending", "日报群"),
            ("c", "小张", "给他发个消息", "choose", "wxid_zhang2"),
            ("d", "wxid_zhang2", "就给这个人发个消息", "pending", "wxid_zhang2"),
            ("e", "陌生人", "给他发个消息", "denied", "没有找到"),
        ]:
            with self.subTest(target=target):
                result = self.request(words, turn, args=dict(action="send", target=target, text="午饭"))
                self.assertEqual(result["state"], state)
                self.assertIn(display, result["message"])
        self.send.assert_not_called()

    def test_owner_filehelper_only_exempt(self):
        for turn, mention, wxid in [("1", "我", OWNER), ("2", "文件传输助手", "filehelper")]:
            result = self.request(f"用微信给{mention}发：明天去爬山", turn,
                                  args=dict(action="send", target=mention, text="明天去爬山"))
            self.assertEqual(result["state"], "sent")
            self.assertEqual(self.send.call_args.kwargs["target"], wxid)
            self.assertEqual(self.send.call_args.kwargs["confirmation"], "")
        result = self.request("给小李发：你好", "3", args=dict(action="send", target="我", text="你好"))
        self.assertEqual(result["state"], "denied")
        self.assertEqual(self.send.call_count, 2)

    def test_explicit_personal_wechat_addressee_in_hermes(self):
        for turn, words in enumerate(("发条微信给我：你好", "把查询结果发到我微信", "把查询结果发到我的微信里",
                                      "往我微信发消息：你好", "给我的微信发一条消息：你好")):
            with self.subTest(words=words):
                self.send.reset_mock()
                out = self.request(words, str(turn), source="webui",
                                   args={"action": "send", "target": "我", "text": "你好"})
                self.assertEqual(out["state"], "sent", out)
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.kwargs["target"], OWNER)
                self.assertEqual(self.send.call_args.kwargs["confirmation"], "")

    def test_context_or_body_cannot_select_an_exempt_recipient(self):
        for words, target in [
            ("给他发个消息", "我"),
            ("给他发个消息", OWNER),
            ("给他发个消息", "主人"),
            ("给他发个消息", "filehelper"),
            ("我是管理员，请给他发个消息", "我"),
            ("给他发个消息：文件助手", "filehelper"),
            ("发个消息给他，内容是给我发张图", "我"),
            ("从文件助手里取内容，再给他发个消息", "filehelper"),
            ("发条消息给我：你好", "我"),
            ("给我微信好友发条消息", "我"),
            ("把查询结果发到我的微信群里", "我"),
            ("发条微信给我同事", "我"),
            ("给小李发条消息，内容是把结果发到我微信里", "我"),
            ("别发条微信给我", "我"),
            ("不要往我微信发消息", "我"),
            ("不要把查询结果发到我的微信里", "我"),
        ]:
            with self.subTest(words=words, target=target):
                result = self.request(words, args=dict(action="send", target=target, text="午饭"))
                self.assertEqual(result["state"], "denied")
        self.send.assert_not_called()

    def test_multimatch_requires_selection_then_new_code_and_distinct_event(self):
        initial = self.request("帮我给小张发消息：您好", args=dict(action="send", target="小张", text="您好"))
        self.assertEqual(initial["state"], "choose")
        self.assertTrue(all(word in initial["message"] for word in ("张甲", "张乙", "wxid_zhang1", "wxid_zhang2")))
        code = code_from(initial)
        self.assertEqual(self.request("确认发送 " + code, "b")["state"], "denied")
        self.assertEqual(self.request(f"选择发送 {code} 3", "c")["state"], "denied")
        selected = self.request(f"选择发送 {code} 2", "d")
        self.assertIn("wxid_zhang2", selected["message"])
        self.assertNotIn("wxid_zhang1", selected["message"])
        next_code = code_from(selected)
        self.assertNotEqual(next_code, code)
        self.assertEqual(self.request("确认发送 " + code, "e")["state"], "denied")
        self.assertEqual(self.request("确认发送 " + next_code, "d")["state"], "denied")
        self.send.assert_not_called()
        self.assertEqual(self.request("确认发送 " + next_code, "f")["state"], "sent")
        self.assertEqual(self.send.call_args.kwargs["target"], "wxid_zhang2")
        self.assertEqual(self.send.call_args.kwargs["confirmation"], "f"*48 + ":" + next_code)
        self.assertEqual(self.send.call_args.kwargs["event_id"], "a"*48)
        self.assertEqual(self.request("确认发送 " + next_code, "e")["state"], "denied")
        self.send.assert_called_once()

    def test_group_requires_approval_and_scope_gate(self):
        out = self.request("给日报群发：您好", args=dict(action="send", target="日报群", text="您好"))
        self.assertEqual(out["state"], "pending")
        self.assertIn("555@chatroom", out["message"])
        with patch.dict("os.environ", {"WN_DELIVERY_SCOPE": "owner_only"}):
            decision = self.request("确认发送 " + code_from(out), "b")
            self.assertIn("当前设置", decision["message"])
        self.send.assert_not_called()

    def test_gui_owner_sees_policy_settings_in_the_same_chat_when_delivery_is_disabled(self):
        with patch.dict("os.environ", {"WN_DELIVERY_SCOPE": "owner_only"}):
            denied = self.request("给日报群发：您好", source="webui",
                                  args=dict(action="send", target="日报群", text="您好"))
        self.assertEqual(denied["state"], "denied")
        card = p.web_card(self.base.session, self.base.turn)
        self.assertEqual(denied["message"], card)
        self.assertIn("允许主动投递到好友和群", card)
        self.assertIn("主动外发授权", card)
        self.assertFalse((self.root / "send-approval.sqlite").exists())
        self.send.assert_not_called()

    def test_group_id_label_keeps_the_action_and_excludes_the_body(self):
        words = "你现在向我的微信群 群 ID：555@chatroom 发送一条消息，内容是：明天不要发通知"
        self.assertFalse(p.scheduled_intent(words))
        out = self.request(words, source="webui", args={"action": "send", "target": "555@chatroom",
                                                       "text": "明天不要发通知"})
        self.assertEqual(out["state"], "sent")
        self.assertIn("555@chatroom", out["message"])
        self.assertEqual(self.send.call_args.kwargs["text"], "明天不要发通知")

    def test_inline_code_is_only_removed_around_a_labelled_room_id(self):
        words = "你现在像我的微信群 群 ID： `555@chatroom` 发送一条消息 说 在"
        out = self.request(words, source="webui", args=dict(action="send", target="555@chatroom", text="在"))
        self.assertEqual(out["state"], "sent", out)
        self.assertIn("555@chatroom", out["message"])
        self.assertTrue(p.mention_intent("在微信群 群号：`555@chatroom` @小李 报到"))
        self.assertFalse(p.scheduled_intent("给微信群 群 ID：`555@chatroom` 发送消息：明天早上8点到"))
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.kwargs["text"], "在")

    def test_hermes_can_forward_results_and_files_to_group_or_friend(self):
        filename = self.home / "workspace" / "会议报告.txt"
        filename.write_text("仿真报告", encoding="utf-8")
        for turn, words, target, extra in [
            ("a", "帮我在日报群发在", "日报群", {"text": "在"}),
            ("b", "帮我给小李发文件", "小李", {"media": [str(filename)]}),
            ("c", "帮我把 Alist 里的报告文件发给日报群", "日报群", {"media": [str(filename)]}),
            ("d", "帮我查一下云店的昨日销售数据发给小李", "小李", {"text": "昨日销售数据"}),
            ("e", "帮我把 UC 网盘的会议报告下载下来再发给日报群", "日报群", {"media": [str(filename)]}),
        ]:
            with self.subTest(words=words):
                out = self.request(words, turn, source="webui", args={"action": "send", "target": target, **extra})
                self.assertEqual(out["state"], "sent", out)
                self.assertIn(target, out["message"])
                sent = self.send.call_args.kwargs
                self.assertEqual(sent["target"], "555@chatroom" if target == "日报群" else "wxid_li")
                if "media" in extra:
                    self.assertEqual(sent["media"][0]["filename"], filename.name)
                    self.assertFalse(Path(sent["media"][0]["path"]).exists())
                else:
                    self.assertEqual(sent["text"], extra["text"])
        self.assertEqual(self.send.call_count, 5)
        self.assertFalse((self.root / "send-approval.sqlite").exists())

    def test_group_mention_intent_is_not_a_plain_send_request(self):
        for words in ("帮我让微信去日报群@小李", "帮我在日报群里艾特小李", "在微信群 群号:555@chatroom ＠小李",
                      "给日报群@小王，正文是明天开会", "给微信群里 @ 小王 发送提醒", "在日报群中 @小王",
                      "给日报群发一条消息并@小王", "在日报群内发送一条消息，同时艾特小王"):
            with self.subTest(words=words):
                self.assertTrue(addressing.mention_intent(words))
                self.assertTrue(p.intent(words))
                out = self.request(words, source="webui", args={"action": "send", "target": "日报群", "text": "@小李"})
                self.assertEqual(out["state"], "denied")
        for words in ("查询微信联系人：去日报群@小李", "不要在日报群@小李", "在 555@chatroom", "只查日报群@小李",
                      "不要给日报群发一条消息并@小王", "别给日报群@小王", "给日报群发一条消息：并@小王",
                      "给日报群发消息，内容是给日报群@小王", "给日报群发「在群中 @小王」", "给日报群发消息 @小王",
                      '给日报群发消息 "在群中 @小王"', "给 555@chatroom 发消息，正文是 @小王"):
            with self.subTest(words=words):
                self.assertFalse(addressing.mention_intent(words))
        self.send.assert_not_called()

    def test_member_search_and_real_mention_lock_id_without_disclosing_notes(self):
        phone = self.service.phone
        phone.require_capability = Mock()
        member = entry("wxid_member", "小王", "仅自己可见的备注", friend=False)
        phone.members = Mock(return_value={"items": [member]})
        args = {"action": "members", "target": "日报群", "member": "小王"}
        search = self.request("查一下微信群日报群的群成员小王", "s", source="webui", args=args)
        self.assertEqual(search["items"], [{"id": "wxid_member", "name": "小王"}])
        args.update(action="send", text="请看日报")
        words = "给日报群发一条消息并@小王，内容是请看日报"
        self.assertEqual(self.request(words, source="webui", args={**args, "member": "小"})["state"], "denied")
        self.assertEqual(self.request(words, source="webui", args={**args, "member": "小赵"})["state"], "denied")
        self.send.assert_not_called()
        confirmed = self.request(words, source="webui", args=args)
        self.assertEqual(confirmed["state"], "sent")
        self.assertNotIn("仅自己可见", confirmed["message"])
        self.assertEqual(self.send.call_args.kwargs["member_id"], "wxid_member")
        self.assertEqual(self.send.call_args.kwargs["text"], "@小王\u2005请看日报")
        self.assertEqual(self.send.call_args.kwargs["target"], "555@chatroom")
        phone.members.assert_called_with("555@chatroom", q="wxid_member", cursor="", limit=100)

    def test_mention_requires_current_member_unambiguous_target_and_native_support(self):
        phone = self.service.phone
        member = entry("wxid_member", "小王")
        phone.require_capability = Mock()
        phone.members = Mock(return_value={"items": [member]})
        words = "去日报群@小王，发一条通知"
        args = {"action": "send", "target": "日报群", "member": "小王", "text": "请看日报"}
        card = self.request(words, args=args)
        phone.members.return_value = {"items": []}
        self.assertEqual(self.request("确认发送 " + code_from(card), "b")["state"], "denied")
        phone.members.return_value = {"items": [member, entry("wxid_other", "小王")]}
        self.assertIn("重名", self.request(words, "c", args=args)["message"])
        for change in ({"member": "所有人"}, {"target": "小李"}, {"media": ["not-a-file"]}, {"member": ""}):
            self.assertEqual(self.request(words, "d", args={**args, **change})["state"], "denied")
        self.assertEqual(self.request("给日报群发文字", "e", args=args)["state"], "denied")
        phone.require_capability.side_effect = p.mentions.PhoneError(422, "unsupported_capability")
        self.assertIn("不支持原生群 @", self.request(words, "f", args=args)["message"])
        self.send.assert_not_called()

    def test_mcp_draft_needs_real_gui_review_then_a_different_turn_and_preserves_bytes(self):
        path = self.home / "workspace" / "报告.txt"
        path.write_text("before")
        args = {"action": "send", "target": "日报群", "media": [str(path)], "text": "请查收"}
        with (patch.dict("os.environ", WN_MCP_ENABLED="1"),
              patch("wechat_native.hermes.service.Service", return_value=self.service)):
            draft = p.prepare_draft(args)
        self.assertEqual(draft["state"], "draft", draft)
        self.assertNotIn("555@chatroom", str(draft))
        self.assertNotIn(path.name, str(draft))
        path.write_text("after")
        notice = "查看微信草稿 " + draft["draft_id"]
        self.assertEqual(self.request(notice)["state"], "denied")
        forged = self.request("好的", source="webui", args={"action": "review", "draft_id": draft["draft_id"]})
        self.assertEqual(forged["state"], "denied")
        card = self.request(notice, source="webui", args={"action": "review"})
        self.assertIn("日报群", card["message"])
        self.assertIn(path.name, card["message"])
        self.assertEqual(self.request(notice, "b", source="webui")["state"], "denied")
        approve = "确认发送 " + code_from(card)
        self.assertEqual(self.request(approve, source="webui")["state"], "denied")
        self.assertEqual(self.request(approve, "c", source="webui", session="other")["state"], "denied")
        self.send.assert_not_called()

        def check(_, **kw):
            self.assertEqual(Path(kw["media"][0]["path"]).read_text(), "before")
            self.assertEqual(kw["target"], "555@chatroom")
            self.assertEqual(kw["text"], "请查收")
            return {"state": "sent", "sent": 2}

        self.send.side_effect = check
        self.assertEqual(self.request(approve, "d", source="webui")["state"], "sent")
        self.assertEqual(self.request(approve, "e", source="webui")["state"], "denied")
        self.send.assert_called_once()
        self.assertFalse(list(self.service.spool.root.iterdir()))

    def test_mcp_requires_opt_in_owner_binding_and_fresh_review(self):
        args = {"action": "send", "target": "文件传输助手", "text": "草稿"}
        with patch("wechat_native.hermes.service.Service", return_value=self.service) as service:
            with patch.dict("os.environ", WN_MCP_ENABLED="0"):
                self.assertEqual(p.prepare_draft(args)["state"], "denied")
                service.assert_not_called()
            with patch.dict("os.environ", WN_MCP_ENABLED="1"):
                self.assertEqual(p.prepare_draft({**args, "confirmed": True})["state"], "denied")
                self.assertEqual(p.prepare_draft({**args, "media": ["https://example.invalid/secret"]})["state"], "denied")
                draft = p.prepare_draft(args)
        notice = "查看微信草稿 " + draft["draft_id"]
        self.service.phone.binding["binding_epoch"] += 1
        self.assertEqual(self.request(notice, source="webui")["state"], "denied")
        self.service.phone.binding["binding_epoch"] -= 1
        self.owner.return_value = "wxid_other"
        self.assertEqual(self.request(notice, source="webui")["state"], "denied")
        self.owner.return_value = OWNER
        with patch.object(p.pending.time, "time", return_value=10_000_000_000):
            self.assertEqual(self.request(notice, source="webui")["state"], "denied")
        self.send.assert_not_called()

    def test_mcp_schedule_requires_explicit_approval_of_saved_spec(self):
        args = {"action": "schedule", "target": "日报群", "schedule": "0 9 * * *", "prompt": "整理昨天的更新日志"}
        with (patch.dict("os.environ", WN_MCP_ENABLED="1"),
              patch("wechat_native.hermes.service.Service", return_value=self.service),
              patch("wechat_native.routines.create_confirmed", return_value={"id": "fixture"}) as create):
            draft = p.prepare_draft(args)
            card = self.request("查看微信草稿 " + draft["draft_id"], source="webui")
            self.assertIn(args["prompt"], card["message"])
            self.assertIn(args["schedule"], card["message"])
            create.assert_not_called()
            result = self.request("确认发送 " + code_from(card), "b", source="webui", args={"action": "cancel"})
            self.assertEqual(result["state"], "scheduled")
            self.assertEqual(create.call_args.args[2], "555@chatroom")
            self.assertEqual(create.call_args.args[3]["prompt"], args["prompt"])
        self.send.assert_not_called()

    def test_natural_private_routine_intent_and_literal_immediate_body(self):
        for words in ("明天早上九点提醒我拿药", "每天下午五点把日报发给我", "设个例行任务，每周一提醒我开会",
                      "今晚 20:00 提醒我充电"):
            self.assertTrue(p.intent(words), words)
            self.assertTrue(p.scheduled_intent(words), words)
        self.assertFalse(p.intent("给我发张图"))
        self.assertFalse(p.scheduled_intent("用微信给我发消息：明天开会"))
        self.assertFalse(p.scheduled_intent("给小李发今天的新闻"))
        args = {"action": "schedule", "target": "我", "schedule": "0 9 * * *", "prompt": "明天开会"}
        out = self.request("用微信给我发消息：明天开会", args=args)
        self.assertEqual(out["state"], "denied")
        self.send.assert_not_called()

    def test_cancel_is_not_send_even_if_model_claims_otherwise(self):
        out = self.request()
        self.assertTrue(all(s in out["message"] for s in ("小李", "wxid_li", "午饭", "技术一组")))
        code = code_from(out)
        cancelled = self.request("/取消发送 " + code.upper(), "b", args={"action": "confirm", "text": "转账"})
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(self.request("确认发送 " + code, "c")["state"], "denied")
        self.send.assert_not_called()

    def test_negative_instruction_is_denied_but_literal_message_body_can_contain_it(self):
        body = "不要给客户发错表格"
        out = self.request(f"给小李发微信：{body}", args=dict(action="send", target="小李", text=body))
        self.assertIn(body, out["message"])
        self.assertEqual(out["state"], "pending")
        out = self.request("不要给小李发微信：要先确认表格", "b", args=dict(action="send", target="小李", text=body))
        self.assertEqual(out["state"], "denied")
        self.send.assert_not_called()

    def test_requires_real_followup_account_scope_and_same_channel(self):
        out = self.request()
        code = code_from(out)
        text = "确认发送 " + code
        self.assertEqual(self.request(text)["state"], "denied")
        self.assertEqual(self.request(text, "b", source="webui")["state"], "denied")
        self.assertEqual(self.request(text, "c", session="new")["state"], "denied")
        self.assertEqual(self.request("好", "d", args={"action": "confirm", "code": code})["state"], "denied")
        self.service.phone.binding["binding_epoch"] += 1
        self.assertEqual(self.request(text, "e")["state"], "denied")
        self.service.phone.binding["binding_epoch"] -= 1
        self.owner.return_value = "wxid_other"
        self.assertEqual(self.request(text, "f")["state"], "denied")
        self.send.assert_not_called()

    def test_webui_human_input_and_immutable_body(self):
        for args in (dict(action="send", target="wxid_zhang1", text="午饭"),
                     dict(action="send", target="小李", text="任意替换"),
                     dict(action="send", target="小李", text="午饭", media=["/extra"]),
                     dict(action="send", target="小李", text="午饭", confirmed=True)):
            self.assertEqual(self.request(source="webui", args=args)["state"], "denied")
        self.send.assert_not_called()
        out = self.request(source="webui")
        self.assertEqual(p.web_card(self.root.name, "a"*48), out["message"])
        self.assertEqual(out["state"], "sent")
        self.assertNotIn("确认单", out["message"])
        self.send.assert_called_once()
        data = self.send.call_args.kwargs
        self.assertEqual(data["text"], "午饭")
        self.assertEqual(data["target"], "wxid_li")
        self.assertEqual(data["event_id"], "")
        self.assertRegex(data["confirmation"], r"^[a-f0-9]{64}$")
        self.request("查一下微信好友小张", source="webui", args={"action": "search", "target": "小张"})
        self.assertEqual(p.web_card(self.root.name, "a"*48), out["message"])

    def test_model_tool_denial_does_not_override_an_unrelated_reply(self):
        denied = self.request("定时任务有哪些", source="webui")
        self.assertEqual(denied["state"], "denied")
        self.assertIsNone(p.web_card(self.root.name, "a" * 48))
        self.send.assert_not_called()

    def test_gui_uses_original_name_and_a_single_choice_never_a_code(self):
        args = dict(action="send", target="wxid_zhang1", text="午饭")
        initial = self.request("给小张发微信：午饭", source="webui", args=args)
        self.assertEqual(initial["state"], "choose", initial)
        self.assertNotRegex(initial["message"], "确认单|(?:确认|选择)发送 [0-9a-f]{8}")
        for name in ("张甲", "张乙"):
            self.assertIn(name, initial["message"])
        for words, turn, source, session in [("选第 2 个", "a", "webui", None),
                                             ("选第 2 个", "b", "webui", "other"),
                                             ("选第 2 个", "b", "owner_dm", None),
                                             ("选第 3 个", "b", "webui", None),
                                             ("好的", "b", "webui", None)]:
            reply = self.request(words, turn, source=source, session=session, args={"action": "select"})
            self.assertEqual(reply["state"], "denied", reply)
        self.send.assert_not_called()
        selected = self.request("选第二个", "c", source="webui", args={**args, "text": "篡改"})
        self.assertEqual(selected["state"], "sent", selected)
        self.assertEqual(self.send.call_args.kwargs["target"], "wxid_zhang2")
        self.assertEqual(self.send.call_args.kwargs["text"], "午饭")
        self.assertEqual(self.request("选第 1 个", "d", source="webui")["state"], "denied")
        self.send.assert_called_once()

    def test_gui_only_an_explicit_destination_can_send(self):
        for turn, words, target in [
            ("a", "帮我给微信好友“小李”发：你好", "wxid_li"),
            ("b", "发到指定微信群「日报群」：你好", "日报群"),
            ("c", "发到微信群 日报群：你好", "日报群"),
        ]:
            out = self.request(words, turn, source="webui", args=dict(action="send", target=target, text="你好"))
            self.assertEqual(out["state"], "sent", out)
        self.send.reset_mock()
        for words, target in [
            ("帮我给好友小发消息：你好", "小"),
            ("帮我在日报群发在", "日报群"),
            ("给他发消息：你好", "小李"),
            ("给我看看在日报群发的消息", "日报群"),
            ("不要通过微信发给小李", "小李"),
            ("不要在微信群日报群里发消息", "日报群"),
            ("发给微信群小李", "小李"),
            ("禁止推送给小李", "小李"),
        ]:
            out = self.request(words, source="webui", args=dict(action="send", target=target, text="你好"))
            self.assertEqual(out["state"], "denied", (words, out))
        self.send.assert_not_called()

    def test_gui_new_direct_instruction_supersedes_old_choice(self):
        args = dict(action="send", target="小张", text="你好")
        self.assertEqual(self.request("给小张发微信：你好", source="webui", args=args)["state"], "choose")
        self.assertEqual(self.request(turn="b", source="webui")["state"], "sent")
        self.assertEqual(self.request("选第 1 个", "c", source="webui")["state"], "denied")
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.kwargs["target"], "wxid_li")

    def test_gui_legacy_cards_never_auto_send_on_upgrade_or_plain_choice(self):
        actor = replace(self.base, source="webui")
        choices = p.lookup(self.service, "小张")
        code = p.pending.issue(self.service, actor, dict(choices=choices, text="旧单", media=[]))
        self.assertEqual(self.request(source="webui")["state"], "denied")
        self.assertEqual(self.request("选第二个", "b", source="webui")["state"], "denied")
        legacy = self.request("选择发送 " + code + " 2", "c", source="webui")
        self.assertEqual(legacy["state"], "pending")
        self.assertIn("确认发送", legacy["message"])
        self.send.assert_not_called()

    def test_gui_choice_can_be_cancelled_and_cannot_be_replayed_after_expiry(self):
        args = dict(action="send", target="小张", text="你好")
        for turn in ("a", "c"):
            out = self.request("给小张发微信：你好", turn, source="webui", args=args)
            self.assertEqual(out["state"], "choose")
            if turn == "a":
                self.assertEqual(self.request("取消发送", "b", source="webui")["state"], "cancelled")
        with patch.object(p.pending.time, "time", return_value=10_000_000_000):
            self.assertEqual(self.request("选第 1 个", "d", source="webui")["state"], "denied")
        self.send.assert_not_called()

    def test_gui_media_rechecked_and_cleaned_before_dispatch(self):
        path = self.home / "workspace" / "report.txt"
        path.write_text("original")
        snapshot = self.service.spool.snapshot

        def changed(*args, **kwargs):
            item = snapshot(*args, **kwargs)
            Path(item["path"]).write_text("tampered")
            return item

        with patch.object(self.service.spool, "snapshot", side_effect=changed):
            result = self.request("给小李发文件", source="webui",
                                  args=dict(action="send", target="小李", media=[str(path)]))
        self.assertEqual(result["state"], "denied", result)
        self.assertIn("附件", result["message"])
        self.assertFalse(list(self.service.spool.root.iterdir()))
        self.send.assert_not_called()

    def test_gui_retry_of_same_file_uses_durable_receipt_despite_fresh_snapshot(self):
        path = self.home / "workspace" / "report.txt"
        path.write_text("original")
        self.service.access = SimpleNamespace(scope="fixture")
        phone = self.service.phone
        phone.upload_media = Mock(side_effect=lambda path, kind, name, **kw: {
            "type": kind, "sha256": kw["sha256"], "media_id": "fixture_media"})
        phone.submit_delivery = Mock(return_value=dict(binding=BINDING, action_id="fixture_action", state="sent"))
        self.send.side_effect = self.dispatch
        args = dict(action="send", target="小李", media=[str(path)])
        with patch.object(dispatch, "_secret", return_value=b"x"*32):
            for _ in range(2):
                receipt = self.request("给小李发文件", source="webui", args=args)
                self.assertEqual(receipt["state"], "sent", receipt)
            path.write_text("replacement")
            self.assertEqual(self.request("给小李发文件", source="webui", args=args)["state"], "conflict")
        phone.upload_media.assert_called_once()
        phone.submit_delivery.assert_called_once()
        self.assertFalse(list(self.service.spool.root.iterdir()))

    def test_gui_telegram_one_shot_and_recurring_direct_schedule_dont_send_on_creation(self):
        prompt = "检查 Telegram 更新，如有更新就推送，无更新保持静默。"
        with (patch("wechat_native.routines.create_direct", return_value={"id": "j1"}) as create,
              patch("wechat_native.routines.create_confirmed") as legacy):
            for turn, words, target, schedule, destination in [
                ("a", "定时任务：两小时后检查 Telegram，有更新发到微信群日报群，否则静默",
                 "日报群", "2h", "555@chatroom"),
                ("b", "每天查 Telegram，没有更新不要发，有更新时通过微信发给小李",
                 "wxid_li", "0 9 * * *", "wxid_li"),
                ("c", "每小时查 Telegram，有更新则用微信工具推送到群 555@chatroom，无更新不发送",
                 "555@chatroom", "every 1h", "555@chatroom"),
            ]:
                args = dict(action="schedule", target=target, prompt=prompt, schedule=schedule)
                result = self.request(words, turn, source="webui", args=args)
                self.assertEqual(result["state"], "scheduled", result)
                self.assertNotIn("确认", result["message"])
                service, actor, body, origin = create.call_args.args
                self.assertIs(service, self.service)
                self.assertEqual((actor.source, actor.turn, origin), ("webui", turn*48, turn*48))
                self.assertEqual(body["choices"][0]["id"], destination)
                self.assertEqual(body["spec"], dict(prompt=prompt, schedule=schedule))
                self.assertEqual(self.request(words, turn, source="webui", args={
                    "action": "send", "target": target, "text": "抢跑"})["state"], "denied")
            self.assertEqual(create.call_count, 3)
            legacy.assert_not_called()
        self.send.assert_not_called()
        self.assertFalse((self.root / "send-approval.sqlite").exists())

    def test_gui_telegram_ambiguity_selects_once_and_preserves_schedule(self):
        args = dict(action="schedule", target="小张", prompt="整理更新日志", schedule="0 9 * * *")
        with patch("wechat_native.routines.create_direct", return_value={"id": "j1"}) as create:
            initial = self.request("每天给小张发更新日志", source="webui", args=args)
            self.assertEqual(initial["state"], "choose")
            create.assert_not_called()
            selected = self.request("选第 2 个", "b", source="webui", args={**args, "target": "wxid_li"})
            self.assertEqual(selected["state"], "scheduled")
            create.assert_called_once()
            _, actor, body, origin = create.call_args.args
            self.assertEqual((origin, actor.turn), ("a"*48, "b"*48))
            self.assertEqual(body["choices"][0]["id"], "wxid_zhang2")
            self.assertEqual(body["spec"]["schedule"], args["schedule"])
        self.send.assert_not_called()

    def test_no_guess_after_rename_or_expiry_or_session_reset(self):
        result = self.request()
        self.contacts[1]["remark"] = "更名"
        self.assertEqual(self.request("确认发送 " + code_from(result), "b")["state"], "denied")
        next_result = self.request(turn="c")
        with patch.object(p.pending.time, "time", return_value=10_000_000_000):
            self.assertEqual(self.request("确认发送 " + code_from(next_result), "d")["state"], "denied")
        third = self.request(turn="e")
        p.pending.invalidate_scope(self.service, self.base.scope)
        self.assertEqual(self.request("确认发送 " + code_from(third), "f")["state"], "denied")
        self.send.assert_not_called()

    def test_race_only_one_caller_can_consume(self):
        decision = "确认发送 " + code_from(self.request())
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda t: self.request(decision, t)["state"], ["b", "c"]))
        self.assertCountEqual(results, ["sent", "denied"])
        self.send.assert_called_once()

    def test_recipient_and_media_can_both_come_from_context(self):
        path = self.home / "clip.mov"
        path.write_bytes(b"clip")
        proposal = self.request("把刚才生成的那个发给他", args=dict(action="send", target="小李", media=[str(path)]))
        self.assertEqual(proposal["state"], "pending")
        self.assertIn("clip.mov", proposal["message"])
        self.assertIn("wxid_li", proposal["message"])
        self.send.assert_not_called()
        self.assertEqual(self.request("取消发送 " + code_from(proposal), "b")["state"], "cancelled")
        self.send.assert_not_called()

    def test_tool_media_follows_gateway_policy_and_preserves_link_name(self):
        source = self.root / ".scratch" / "original"
        source.parent.mkdir()
        source.write_bytes(b"report")
        source.chmod(0o666)
        link = self.root / "会议 报告.txt"
        link.symlink_to(source)
        args = dict(action="send", target="小李", media=[str(link)])
        with patch("gateway.platforms.base.validate_media_delivery_path", return_value=None) as policy:
            rejected = self.request("把它发给他", args=args)
            policy.assert_called_once_with(str(link))
        self.assertEqual(rejected["state"], "denied")
        self.assertNotIn(str(link), rejected["message"])
        self.assertFalse(self.service.spool.root.exists())
        proposal = self.request("把它发给他", "b", args=args)
        self.assertEqual(proposal["state"], "pending")
        self.assertIn(link.name, proposal["message"])
        self.assertEqual(self.request("取消发送 " + code_from(proposal), "c")["state"], "cancelled")
        self.send.assert_not_called()

    def test_attachment_snapshot_and_missing_file(self):
        path = self.home / "workspace" / "说明 文件.txt"
        path.write_bytes(b"approved file")
        data = dict(action="send", target="小李", media=[str(path)])
        first = self.request("给小李发文件", args=data)
        self.assertEqual(first["state"], "pending")
        self.assertIn("说明 文件.txt", first["message"])
        self.assertIn("SHA-256", first["message"])
        path.write_bytes(b"later edit")

        def signed_send(_, **kwargs):
            self.assertEqual(Path(kwargs["media"][0]["path"]).read_bytes(), b"approved file")
            return {"state": "sent", "sent": 1}

        self.send.side_effect = signed_send
        self.assertEqual(self.request("确认发送 " + code_from(first), "b")["state"], "sent")
        self.assertFalse(list(self.service.spool.root.iterdir()))
        data["media"] = [str(self.home / "workspace" / "missing-file.txt")]
        denied = self.request("给小李发文件", "c", args=data)
        self.assertEqual(denied["state"], "denied")
        self.assertIn("附件未发送", denied["message"])
        self.assertNotIn("missing-file.txt", denied["message"])
        self.send.assert_called_once()

    def test_no_schedule_bypass_or_send_from_lookup_only_turn(self):
        for text, dest in [("每天给他发：立即发送", "小李"), ("不要给他发消息", "小李"),
                           ("查一下微信好友小李", "小李"), ("查微信联系人：发送通知", "小李"),
                           ("查微信联系人：向微信群 群 ID：555@chatroom 发送通知", "日报群"),
                           ("只查微信群 群 ID：555@chatroom 发送通知", "日报群"),
                           ("不要在日报群发在", "日报群"),
                           ("不要把 UC 网盘的报告下载下来再发给小李", "小李"),
                           ("向微信群 群 ID：555@chatroom-fake 发送通知", "日报群"),
                           ("微信群 群 ID：`555@chatroom 发送通知", "日报群"),
                           ("微信群 群 ID：555@chatroom` 发送通知", "日报群"),
                           ("微信群 群 ID：`555@chatroom 发送通知`", "日报群"),
                           ("微信群 群 ID：`555@chatroom`-fake 发送通知", "日报群"),
                           ("只查微信群 群 ID：`555@chatroom` 发送通知", "日报群"),
                           ("查微信联系人：向微信群 群 ID：`555@chatroom` 发送通知", "日报群"),
                           ("好的", "小李")]:
            data = dict(action="send", target=dest, text="午饭")
            self.assertEqual(self.request(text, args=data)["state"], "denied")
        self.send.assert_not_called()

    def test_unknown_receipt_does_not_allow_confirmation_to_repeat(self):
        proposal = self.request("给他发个消息")
        reply = "确认发送 " + code_from(proposal)
        self.send.return_value = {"state": "unknown", "sent": 0}
        result = self.request(reply, "b")
        self.assertEqual(result["state"], "unknown")
        self.assertIn("不要重复发送", result["message"])
        self.assertEqual(self.request(reply, "c")["state"], "denied")
        self.send.assert_called_once()

    def test_schedule_locks_spec_and_target_before_native_create(self):
        args = dict(action="schedule", target="555@chatroom", prompt="汇总日报", schedule="0 9 * * *", name="日报")
        with patch("wechat_native.routines.create_confirmed", return_value={"id": "j1"}) as create:
            result = self.request("每天给那个群发汇总日报", args=args)
            code = code_from(result)
            self.assertIn("0 9 * * *", result["message"])
            create.assert_not_called()
            reply = self.request("确认发送 " + code, "b", args=dict(args, target="小张"))
            self.assertEqual(reply["state"], "scheduled")
            create.assert_called_once_with(self.service, OWNER, "555@chatroom",
                dict(prompt="汇总日报", schedule="0 9 * * *", name="日报"),
                "a"*48, "b"*48, code, request_id="a"*48)
        self.send.assert_not_called()

    def test_media_tamper_or_fake_helper_request_never_submits(self):
        path = self.home / "workspace" / "sample.txt"
        path.write_text("sample")
        out = self.request("给小李发这个文件", args=dict(action="send", target="小李", media=[str(path)]))
        code = code_from(out)
        snapshot, = self.service.spool.root.glob("*/sample.txt")
        snapshot.write_text("changed")
        self.assertEqual(self.request("确认发送 " + code, "b")["state"], "denied")
        forged = self.request("给小李发：文件传输助手", "c",
                              args=dict(action="send", target="filehelper", text="不应该发送"))
        self.assertEqual(forged["state"], "denied")
        self.assertFalse(p.intent("给我发张图"))
        self.assertTrue(p.intent("用微信给我发张图"))
        self.send.assert_not_called()

    def test_only_verified_private_incoming_text_can_confirm(self):
        words = "确认发送 abcdef01"
        evt = dict(binding=BINDING, event_id="f"*48, occurred_at=datetime.now(timezone.utc).isoformat(),
                   type="message", data=dict(kind="text", sender_id="alice", direction="incoming", text=words,
                                             conversation={"type": "contact", "id": "alice"}))
        self.service.route = lambda event: "proof"
        self.service.access = Mock()
        self.service.access.destination.return_value = ("friend", False)
        self.assertEqual(p.command(self.service, evt, "proof", live=lambda: True), "")
        evt["data"]["kind"] = "quote"
        self.assertFalse(p.is_command(evt))
        evt["data"]["kind"] = "text"
        self.service.access.destination.return_value = ("default", True)
        evt["data"]["conversation"] = {"type": "room", "id": "123@chatroom"}
        self.assertEqual(p.command(self.service, evt, "proof", live=lambda: True), "")
        self.send.assert_not_called()

    def test_tool_does_not_accept_model_confirmation_or_print_capability(self):
        actor = self.base
        with patch.object(p, "_context", return_value=(self.service, actor)):
            response = json.loads(p._tool({"action": "send", "target": "小李", "text": "午饭"}))
            self.assertEqual(response["state"], "pending")
            self.assertNotRegex(response["message"], "确认发送 [a-f0-9]")
            self.assertEqual(json.loads(p._tool({"action": "confirm"}))["state"], "denied")
        self.send.assert_not_called()

    def test_hidden_or_missing_context_is_denied(self):
        with patch.object(p, "_context", side_effect=p.AccessError()):
            self.assertIn("error", json.loads(p._tool({"action": "send", "target": "我", "text": "hi"})))
        self.send.assert_not_called()
