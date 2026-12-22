"""Direct, structured owner actions. No network or third-party recipients."""
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wechat_native import proactive as p, dispatch
from wechat_native.core import addressing
from wechat_native.hermes import routines
from wechat_native.outbound import Spool
from wechat_native.phone import PhoneError

OWNER = "wxid_owner"
BINDING = {"ledger_id": "lab", "account_id": "bound", "installation_id": "i", "binding_epoch": 3}


def entry(wxid, name, remark="", friend=True):
    return {"target": {"type": "room" if wxid.endswith("@chatroom") else "contact", "id": wxid},
            "nickname": name, "remark": remark, "is_friend": friend}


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
        self.contacts += [entry("888@chatroom", "星河", friend=False), entry("999@chatroom", "远山", friend=False)]
        self.enterContext(patch('wechat_native.compat.native.validate_media_delivery_path',
                                side_effect=lambda path: path if Path(path).is_file() else None))
        self.members = [entry("wxid_li", "小李", "我的私人备注"), entry("wxid_zhang1", "小张"),
                        entry("wxid_zhang2", "小张"), entry("wxid_wang", "小王")]
        self.service.phone.members = lambda room, q, **_: {"items": [
            row for row in self.members if q in row['nickname'] or q in row['target']['id']]}
        self.file = self.home / 'workspace' / '最新 [1].sh'
        self.file.write_bytes(b'fixture only')

    def actor(self, words="", turn="a", *, source="webui", live=lambda: True):
        room = "333@chatroom" if source == "owner_room" else ""
        return p.Actor(source, OWNER, self.root.name, turn*48, BINDING.copy(), live, room_id=room)

    def request(self, words="", turn="a", *, source="webui", args=None, **kw):
        if args is None:
            args = dict(action="send", target="小李", text="午饭")
        return p._run(self.service, self.actor(words, turn, source=source, **kw), args)

    def post(self, **kw):
        return self.request(args={"action":"send", **kw})

    def real_receipts(self):
        self.service.access = SimpleNamespace(scope="fixture")
        phone = self.service.phone
        phone.require_capability = Mock()
        phone.upload_media = Mock(side_effect=lambda path, kind, name, **kw: {
            "type": kind, "sha256": kw["sha256"], "media_id": "fixture_media"})
        phone.submit_delivery = Mock(side_effect=lambda key, req, **kw: dict(
            binding=BINDING, action_id="fixture_" + key[:20], state="sent"))
        self.send.side_effect = self.dispatch
        self.enterContext(patch.object(dispatch, "_secret", return_value=b"x"*32))
        return phone

    def test_search_alias_room_id_only_friends(self):
        for query, wxid in [("技术一组", "wxid_li"), ("日报群", "555@chatroom"), ("wxid_li", "wxid_li")]:
            result = self.request("刚才提到那位", args={"action": "search", "target": query})
            self.assertEqual([item["id"] for item in result["items"]], [wxid])
        self.assertEqual(p.lookup(self.service, "陌生人"), [])
        self.send.assert_not_called()

    def test_followup_words_are_not_action_parameters(self):
        for phrase in ('把最新版发送到星河这个微信群', '发给刚才那个群', '继续发吧', '把明天的报表发送到星河',
                       '你告诉他 星河 这个群名字不就好了。', '收到', '往上次那个地方传一下', ''):
            with self.subTest(phrase=phrase):
                result = self.request(phrase, args=dict(action="send", target="星河", media=[str(self.file)]))
                self.assertEqual(result['state'], 'sent', result)
                self.assertEqual(self.send.call_args.kwargs['target'], '888@chatroom')
                self.assertEqual(self.send.call_args.kwargs['media'][0]['filename'], self.file.name)
                self.assertFalse(hasattr(self.actor(phrase), 'words'))
        self.assertFalse(list(self.service.spool.root.iterdir()))

    def test_literal_body_and_transformed_content_never_reparsed(self):
        msg = '文件状态：明天 12:30 发布。\n备注 “不要发给他” 是原消息里的引用。'
        result = self.request('把这张表格也带上，正文是你整理的内容',
                              args=dict(action="send", target="星河", text=msg, media=[str(self.file)]))
        self.assertEqual(result['state'], 'sent')
        self.assertEqual(self.send.call_args.kwargs['text'], msg)
        self.assertEqual(len(self.send.call_args.kwargs['media']), 1)

    def test_search_without_query_and_over_four_pages(self):
        self.contacts.extend(entry('wxid_user'+str(i), '工程部'+str(i)) for i in range(25))
        result = self.request(args={'action':'search'})
        self.assertIn('wxid_user24', [row['id'] for row in result['items']])
        self.assertEqual(self.post(target='工程部2', text='完成')['target'], 'wxid_user2')

    def test_repeated_directory_cursor_is_not_a_unique_match(self):
        self.service.phone.contacts = lambda **kw: {'items':self.contacts[:1], 'next_cursor':'bad'}
        self.assertIn('游标', self.post(target='联系人', text='你好')['message'])
        self.send.assert_not_called()

    def test_unknown_contact(self):
        self.assertEqual(self.post(target='完全不存在的联系人', text='完成')['state'],'failed')
        self.send.assert_not_called()

    def test_stale_exact_id_cannot_fall_back_to_substring(self):
        self.assertEqual(self.post(target='wxid_l', text='完成')['state'],'failed')
        self.send.assert_not_called()

    def test_ambiguous_returns_candidates_and_any_later_turn_can_choose(self):
        first = self.post(target='小张', text='好')
        self.assertEqual(first['state'], 'choose')
        self.assertEqual(len(first['items']), 2)
        self.send.assert_not_called()
        result = self.request('上次问报表的那位', turn='b',
                              args=dict(action='send', target='wxid_zhang2', text='整理完成'))
        self.assertEqual(result['target'],'wxid_zhang2')
        self.assertFalse((self.root / 'send-approval.sqlite').exists())

    def test_ambiguous_and_missing_destinations_do_not_cancel_other_recipients(self):
        result = self.post(targets=["小张", "星河", "不存在", " ", "小李"], text="完成")
        self.assertEqual(result["state"], "partial")
        self.assertEqual([r["state"] for r in result["results"]], ["choose", "sent", "failed", "failed", "sent"])
        self.assertEqual(len(result["results"][0]["items"]), 2)
        self.assertEqual(result["results"][2]["target"], "不存在")
        self.assertEqual([call.kwargs["target"] for call in self.send.call_args_list],
                         ["888@chatroom", "wxid_li"])

    def test_lookup_error_for_one_recipient_and_restriction_for_another(self):
        directory = self.service.phone.contacts
        def sometimes_offline(q, **kwargs):
            if q == "星河":
                raise PhoneError(503, "not_ready")
            return directory(q=q, **kwargs)
        self.service.phone.contacts = sometimes_offline
        with patch.dict("os.environ", WN_DELIVERY_SCOPE="owner_only"):
            result = self.post(targets=["星河", "小李", "owner"], text="通知")
        self.assertEqual([row["state"] for row in result["results"]], ["failed", "denied", "sent"])
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.kwargs["target"], OWNER)

    def test_incomplete_automatic_routes_never_silently_modify_a_schedule(self):
        with patch.object(routines, "create_direct") as create:
            result = self.request(args=dict(action="schedule", targets=["星河", "小张"],
                                            schedule="1m", prompt="发更新"))
            self.assertEqual(result["state"], "choose")
            create.assert_not_called()
        self.send.assert_not_called()

    def test_only_exact_names_and_stable_ids_select_a_recipient(self):
        # One substring is a search result, not an instruction to send to it.
        self.contacts += [entry("wxid_daily", "日报"), entry("wxid_a", "小刘 / 设计"),
                          entry("919@chatroom", "管理员", friend=False)]
        for query, count in (("远", 1), ("日报", 2), ("小刘", 1), ("管理员", 2)):
            with self.subTest(query=query):
                result = self.post(target=query, text="通知")
                self.assertEqual(result["state"], "choose")
                self.assertEqual(len(result["items"]), count)
        self.assertEqual(self.post(target="星河", member="小", text="查收")["state"], "choose")
        self.assertEqual(self.post(target="星河", member="李", text="查收")["state"], "choose")
        self.send.assert_not_called()
        self.assertEqual(self.post(target="919@chatroom", text="通知")["target"], "919@chatroom")
        self.assertEqual(self.post(target="wxid_daily", text="通知")["target"], "wxid_daily")

    def test_owner_room_can_forward_or_mention_but_plain_reply_is_still_event_bound(self):
        result = self.request(source="owner_room", args=dict(action="send", text="最新消息",
                              targets=["本群", "owner", "filehelper", "星河", "小李"]))
        self.assertEqual(result["state"], "sent")
        self.assertNotIn("wxid_li", result["message"])
        self.assertNotIn("技术一组", result["message"])
        self.assertNotIn("888@chatroom", result["message"])
        for index, call in enumerate(self.send.call_args_list):
            kw = call.kwargs
            self.assertEqual((kw["source"], kw["event_id"]), ("owner_room", "a"*48))
            self.assertEqual(len(kw["confirmation"]), 0 if index == 0 else 64)
        self.send.reset_mock()
        self.request(source="owner_room", args=dict(action="send", target="本群", members=["小王", "小李"]))
        self.assertEqual(self.send.call_args.kwargs["member_ids"], ["wxid_wang", "wxid_li"])
        self.assertRegex(self.send.call_args.kwargs["confirmation"], "^[0-9a-f]{64}$")
        self.assertEqual(self.send.call_args.kwargs["target"], "333@chatroom")

    def test_mix_rooms_and_friends_and_only_skip_unresolved_mentions(self):
        original = self.service.phone.members
        self.service.phone.members = lambda room, **kw: (
            {"items": []} if room == "999@chatroom" else original(room, **kw))
        result = self.request(source="owner_room", args=dict(action="send", text="查阅更新",
                              targets=["本群", "远山", "小李", "星河"], members=["小李", "小王"]))
        self.assertEqual(result["state"], "partial")
        self.assertEqual([item["state"] for item in result["results"]], ["sent", "failed", "sent", "sent"])
        first, friend, last = [call.kwargs for call in self.send.call_args_list]
        self.assertEqual(first["member_ids"], last["member_ids"])
        self.assertEqual(first["member_ids"], ["wxid_li", "wxid_wang"])
        self.assertNotIn("member_ids", friend)
        self.assertEqual(friend["text"], "查阅更新")

    def test_group_card_and_public_nickname_both_match_without_exposing_private_remarks(self):
        first = self.members[0]
        first.update(room_nickname="值班小李", display_name="我的私人备注")
        self.service.phone.members = lambda room, q, **_: {"items": [first]}
        for query in ("值班小李", "小李", "wxid_li"):
            self.assertEqual(self.post(target="星河", member=query)["state"], "sent")
            self.assertEqual(self.send.call_args.kwargs["text"], "@值班小李\u2005")
        first.pop("room_nickname")
        self.assertEqual(self.post(target="星河", member="小李")["state"], "sent")
        self.assertEqual(self.send.call_args.kwargs["text"], "@小李\u2005")
        candidate = self.post(target="星河", member="我的私人备注")
        self.assertEqual(candidate["state"], "choose")
        self.assertNotIn("私人", str(candidate["items"]))

    def test_partial_failure_preserves_each_result(self):
        self.send.side_effect = [{'state':'sent','sent':1}, {'state':'failed','code':'queue_full','message':'手机队列已满'}]
        result = self.post(targets=['星河', '小李'], text='完成')
        self.assertEqual(result['state'],'partial')
        self.assertEqual(result['sent'],1)
        self.assertEqual([it['state'] for it in result['results']], ['sent','failed'])
        self.assertIn('队列',result['message'])

    def test_unknown_is_never_success(self):
        self.send.side_effect = [{'state':'unknown','sent':0}, {'state':'sent','sent':1}]
        result = self.post(target=['星河','小李'],text='内容')
        self.assertEqual(result['state'],'unknown')
        self.assertEqual(result['sent'],1)
        self.assertIn('回执',result['message'])

    def test_batch_accepts_both_shapes_and_deduplicates_aliases(self):
        for field in ('target','targets'):
            self.send.reset_mock()
            result = self.post(**{field:['小李','技术一组','星河','888@chatroom','远山']},text='更新')
            self.assertEqual([r['target'] for r in result['results']], ['wxid_li','888@chatroom','999@chatroom'])
            self.assertEqual(result['sent'],3)
            self.assertEqual(len({call.kwargs['operation'] for call in self.send.call_args_list}),3)

    def test_multiple_native_mentions_with_attachments_and_no_private_notes(self):
        result = self.post(target='星河',members=['小李','小王','wxid_li'],text='查看附件',media=[str(self.file)])
        self.assertEqual(result['state'],'sent')
        args = self.send.call_args.kwargs
        self.assertEqual(args['member_ids'], ['wxid_li','wxid_wang'])
        self.assertEqual(args['text'],'@小李\u2005@小王\u2005查看附件')
        self.assertNotIn('私人',str(args))
        self.assertEqual(len(args['media']),1)

    def test_native_mention_without_text(self):
        result = self.post(target='星河', member=['小王'])
        self.assertEqual(result['state'],'sent')
        self.assertEqual(self.send.call_args.kwargs['member_id'],'wxid_wang')
        self.assertEqual(self.send.call_args.kwargs['text'],'@小王\u2005')

    def test_members_query_without_name(self):
        result = self.request(args=dict(action='members',target='星河'))
        self.assertEqual(len(result['items']),4)
        self.assertNotIn('私人', str(result))
        self.send.assert_not_called()

    def test_mention_ambiguity_returns_room_and_member_ids(self):
        result = self.post(target='星河',member='小张',text='查看')
        self.assertEqual(result['state'],'choose')
        self.assertEqual(result['room'],'888@chatroom')
        self.assertEqual(len(result['items']),2)
        self.send.assert_not_called()

    def test_mention_is_not_replaced_with_ordinary_text(self):
        for target, member in [('小李','小王'), ('星河','所有人'), ('星河','不在群里'), ('星河','wxid_w')]:
            self.assertEqual(self.post(target=target,member=member,text='查收')['state'],'failed')
        self.send.assert_not_called()

    def test_dynamic_cron_may_send_to_any_directory_target(self):
        for who in ('星河','小李','远山'):
            result = self.request(source='cron',args=dict(action='send',target=who,text='TG 数据'))
            self.assertEqual(result['state'],'sent')
            self.assertEqual(self.send.call_args.kwargs['source'],'cron')
            self.assertRegex(self.send.call_args.kwargs['confirmation'], '^[0-9a-f]{64}$')

    def test_cron_cannot_schedule_recursively(self):
        result = self.request(source='cron',args=dict(action='schedule',schedule='5m',prompt='下一轮'))
        self.assertEqual(result['state'],'denied')

    def test_schedule_is_not_inferred_from_time_words(self):
        with patch.object(routines,'create_direct',return_value={'id':'job'}) as create:
            self.request('明天的报表', args=dict(action='send',target='星河',text='下一周'))
            create.assert_not_called()
            for recipients in ([], ['星河','小李']):
                args = dict(action='schedule',schedule='0 9 * * *',prompt='查 TG 更新',targets=recipients)
                result = self.request('就这样安排吧',args=args)
                self.assertEqual(result['state'],'scheduled',result)
                self.assertEqual(len(result['targets']),len(recipients))
        self.send.assert_called_once()

    def test_omitted_schedule_target_uses_origin_and_empty_array_is_tools_only(self):
        base = dict(action="schedule", schedule="in 1m", prompt="收集频道更新")
        with patch.object(routines, "create_direct", return_value={"id": "job"}):
            for source, expected in (("owner_dm", [OWNER]), ("owner_room", ["333@chatroom"]),
                                     ("webui", []), ("mcp", [])):
                with self.subTest(source=source):
                    self.assertEqual(self.request(source=source, args=base)["targets"], expected)
                    self.assertEqual(self.request(source=source, args=dict(base, targets=[]))["targets"], [])
            resumed = p.Actor("webui", OWNER, "s", "t", BINDING.copy(), lambda: True, room_id="333@chatroom")
            self.assertEqual(p._run(self.service, resumed, base)["targets"], ["333@chatroom"])

    def test_file_then_text_with_repeat_uses_actual_receipts(self):
        phone = self.real_receipts()
        file = dict(action='send',target='星河',media=[str(self.file)])
        for _ in range(2):
            self.assertEqual(self.request('发完文件再补一句文字',args=file)['state'],'sent')
            self.assertEqual(self.post(target='888@chatroom',text='补充')['state'],'sent')
        self.assertEqual(phone.submit_delivery.call_count,2)
        phone.upload_media.assert_called_once()
        self.assertEqual([c.args[1]['content']['type'] for c in phone.submit_delivery.call_args_list], ['file','text'])

    def test_retry_survives_fresh_snapshot_but_explicit_key_pins_bytes(self):
        phone = self.real_receipts()
        args = dict(target='小李',media=[str(self.file)],request_id='file-1')
        self.assertEqual(self.post(**args)['state'],'sent')
        self.assertTrue(self.post(**args)['replayed'])
        self.file.write_bytes(b'replacement')
        self.assertEqual(self.post(**args)['state'],'conflict')
        phone.submit_delivery.assert_called_once()
        self.assertFalse(list(self.service.spool.root.iterdir()))

    def test_new_content_is_an_independent_operation(self):
        phone = self.real_receipts()
        for data in (b'one',b'two',b'two'):
            self.file.write_bytes(data)
            self.assertEqual(self.post(target='小李',media=[str(self.file)])['state'],'sent')
        self.assertEqual(phone.submit_delivery.call_count,2)

    def test_identical_body_with_distinct_request_ids_can_be_intentional(self):
        phone = self.real_receipts()
        for key in ('a','b','a'):
            self.assertEqual(self.post(target='星河',text='在',request_id=key)['state'],'sent')
        self.assertEqual(phone.submit_delivery.call_count,2)

    def test_distinct_hermes_invocations_can_intentionally_send_identical_content(self):
        phone = self.real_receipts()
        key = ContextVar("test_call")
        with patch("wechat_native.compat.native._approval_tool_call_id", key):
            for call_id in ("one", "two", "one"):
                token = key.set(call_id)
                try:
                    result = self.post(target="星河", text="在吗")
                    self.assertEqual(result["state"], "sent")
                finally:
                    key.reset(token)
        self.assertTrue(result["replayed"])
        self.assertEqual(phone.submit_delivery.call_count, 2)

    def test_explicit_retry_key_wins_over_new_invocation_and_pins_successful_destinations(self):
        phone = self.real_receipts()
        with patch.object(p, "_live_call_id", side_effect=["a", "b", "c"]):
            for _ in range(2):
                result = self.post(targets=["小张", "星河"], text="提醒", request_id="ping")
                self.assertEqual(result["state"], "partial")
            self.assertTrue(result["results"][1]["replayed"])
            result = self.post(targets=["小李", "星河"], text="提醒", request_id="ping")
            self.assertEqual(result["state"], "conflict")
        phone.submit_delivery.assert_called_once()

    def test_recipient_recovery_does_not_require_repeating_successful_delivery(self):
        phone = self.real_receipts()
        args = dict(targets=["owner", "小李"], text="更新", request_id="case")
        with patch.dict("os.environ", WN_DELIVERY_SCOPE="owner_only"):
            first = self.post(**args)
        self.assertEqual([r["state"] for r in first["results"]], ["sent", "denied"])
        second = self.post(**args)
        self.assertEqual(second["state"], "sent")
        self.assertTrue(second["results"][0]["replayed"])
        self.assertEqual([c.args[1]["target"]["id"] for c in phone.submit_delivery.call_args_list],
                         [OWNER, "wxid_li"])

    def test_retry_different_alias_and_partial_recipient_overlap(self):
        phone = self.real_receipts()
        self.post(targets=['星河','小李'],text='更新')
        self.post(targets=['wxid_li','远山'],text='更新')
        self.assertEqual(phone.submit_delivery.call_count,3)

    def test_explicit_retry_cannot_redirect_after_contact_is_replaced(self):
        phone = self.real_receipts()
        args = dict(action="send", targets=["星河", "小李"], text="更新", request_id="report-7")
        self.assertEqual(self.request(source="mcp", args=args)["sent"], 2)
        alias = dict(args, targets=["wxid_li", "888@chatroom"])
        self.assertEqual(self.request(source="mcp", args=alias)["state"], "sent")
        self.contacts[1] = entry("wxid_new", "小李")
        changed = self.request(source="mcp", args=args)
        self.assertEqual((changed["state"], changed["code"]), ("conflict", "recipient_changed"))
        self.assertEqual(phone.submit_delivery.call_count, 2)

    def test_admin_dm_explicit_retry_in_another_turn_checks_original_receipt(self):
        phone = self.real_receipts()
        args = dict(action="send", target="星河", text="更新", request_id="report-7")
        self.assertEqual(self.request(source="owner_dm", args=args)["state"], "sent")
        self.assertTrue(self.request(turn="b", source="owner_dm", args=args)["replayed"])
        phone.submit_delivery.assert_called_once()

    def test_dm_ambiguity_preserves_the_agent_question(self):
        result = self.request(source="owner_dm", args=dict(action="send", target="小张", text="更新"))
        self.assertEqual(result["state"], "choose")
        ticket = SimpleNamespace(thread=self.root.name, event={"event_id": "a" * 48})
        with patch.object(p.favorites, "owner_ticket", return_value=True):
            self.assertIsNone(p.card(ticket))
        self.send.assert_not_called()

    def test_repeating_cron_request_key_is_scoped_to_execution(self):
        phone = self.real_receipts()
        for eid in ('a','a','b'):
            self.request(turn=eid,source='cron',args=dict(action='send',target='星河',text='TG',request_id='task'))
        self.assertEqual(phone.submit_delivery.call_count,2)

    def test_personal_targets_are_not_gated_by_pronouns(self):
        for alias,uid in [('本人',OWNER), ('owner',OWNER), ('wxid_owner',OWNER), ('文件助手','filehelper')]:
            self.assertEqual(self.post(target=alias,text='结果')['target'],uid)
            self.assertEqual(self.send.call_args.kwargs['confirmation'],'')

    def test_personal_and_external_in_single_batch(self):
        self.post(targets=['本人','小李','文件助手'],text='通知')
        self.assertEqual([bool(c.kwargs['confirmation']) for c in self.send.call_args_list],[False,True,False])

    def test_bogus_shape_or_authority_cannot_dispatch(self):
        for bad in ({'confirmation':'abc'}, {'owner':OWNER}, {'member':42}, {'media':'wrong'}, {'action':'confirm'},
                    {'actor':'webui'}, {'source':'cron'}, {'targets':['小李']}, {'request_id':''}, {'target':[]},
                    {'target':{'id':'小李'}}, {'media':[None]}, {'target':' 小李\n'}):
            result=self.post(**{'target':'小李','text':'hello',**bad})
            self.assertEqual(result['state'],'failed',(bad,result))
        self.send.assert_not_called()

    def test_unknown_or_inactive_source_is_refused_before_lookup(self):
        for source in ('friend','other_agent','group',''):
            self.assertEqual(self.request(source=source)['state'],'denied')
        self.assertEqual(self.request(live=lambda:False)['state'],'denied')
        self.send.assert_not_called()

    def test_binding_changed_while_resolving(self):
        directory=self.service.phone.contacts
        def changed(**kw):
            self.service.phone.binding['binding_epoch']=100
            return directory(**kw)
        self.service.phone.contacts=changed
        self.assertEqual(self.request()['state'],'denied')
        self.send.assert_not_called()

    def test_no_implicit_force_when_owner_explicitly_disabled(self):
        with patch.dict('os.environ',WN_DELIVERY_SCOPE='owner_only'):
            self.assertEqual(self.post(target='小李',text='你好')['state'],'denied')
            self.assertEqual(self.post(target='本人',text='你好')['state'],'sent')
        self.send.assert_called_once()

    def test_unauthenticated_tool_has_no_fallback(self):
        with patch.object(p,'_context',side_effect=p.AccessError()):
            self.assertIn('error',json.loads(p._tool(dict(action='send',target='小李',text='你好'))))
        self.send.assert_not_called()

    def test_phone_directory_offline_not_claimed_as_permission_failure(self):
        self.service.phone.contacts=Mock(side_effect=PhoneError(503,'not_ready'))
        result=self.post(target='小李',text='在')
        self.assertEqual(result['state'],'failed')
        self.assertIn('手机',result['message'])
        self.send.assert_not_called()

    def test_missing_file_is_not_an_auth_error_even_in_cron(self):
        for source in ('cron','webui','mcp'):
            result=self.request(source=source,args=dict(action='send',target='小李',media=[str(self.file)+'-missing']))
            self.assertEqual(result['state'],'failed')
            self.assertIn('文件',result['message'])
            self.assertNotIn('授权',result['message'])
        self.send.assert_not_called()

    def test_invalid_second_attachment_cleans_first(self):
        result=self.post(target='小李',media=[str(self.file),'https://example.invalid/remote'])
        self.assertIn('第 2 个附件',result['message'])
        self.assertIn('本地绝对路径',result['message'])
        self.assertFalse(list(self.service.spool.root.iterdir()))
        self.send.assert_not_called()

    def test_link_filename_preserved_and_bytes_snapshotted(self):
        link=self.file.with_name('转发名称.txt')
        link.symlink_to(self.file)
        with patch('wechat_native.compat.native.validate_media_delivery_path',return_value=str(self.file)):
            self.post(target='小李',media=[str(link)])
        item,=self.send.call_args.kwargs['media']
        self.assertEqual(item['filename'],link.name)
        self.assertFalse(Path(item['path']).exists())

    def test_standalone_preview_has_no_side_effects(self):
        result=p.preview(self.service,self.actor(source='mcp'),dict(action='send',target='文件助手',text='private'))
        self.assertEqual(result['state'],'draft')
        self.assertNotIn('private',str(result))
        self.assertFalse((self.root/'send-approval.sqlite').exists())
        self.send.assert_not_called()

    def test_owner_dm_uses_original_event_and_signed_direct_channel(self):
        result=self.request('继续发吧',source='owner_dm')
        self.assertEqual(result['state'],'sent')
        self.assertEqual(self.send.call_args.kwargs['event_id'],'a'*48)
        self.assertRegex(self.send.call_args.kwargs['confirmation'],'^[0-9a-f]{64}$')
        self.assertEqual(self.send.call_args.kwargs['source'],'owner_dm')

    def test_admin_private_receipt_can_report_multiple_actions(self):
        self.request(source='owner_dm')
        self.request(source='owner_dm',args=dict(action='send',target='星河',text='好'))
        ticket=SimpleNamespace(thread=self.root.name,event={'event_id':'a'*48})
        with patch.object(p.favorites,'owner_ticket',return_value=True):
            result=p.card(ticket)
            self.assertIn('星河',result.text)
            self.assertIn('小李',result.text)
            self.assertIsNone(p.card(ticket))

    def test_same_chat_receipt_records_only_the_confirmed_attachment_prefix(self):
        second = self.file.with_name("另一个文件")
        second.write_bytes(b"another")
        paths = [str(self.file), str(second)]
        ticket = SimpleNamespace(thread=self.root.name, event={"event_id": "a" * 48})
        with patch.object(p.favorites, "owner_ticket", return_value=True):
            args = dict(action="send", target="小李", media=paths)
            self.request(source="owner_dm", args=args)
            self.assertEqual(p.card(ticket).files, frozenset())
            self.send.return_value = dict(state="failed", parts=3, sent=2, action_id="failed")
            self.request(source="owner_dm", args=dict(args, target="owner", text="明细"))
            self.request(source="owner_dm", args=dict(action="send", target="小张", text="更新"))
            card = p.card(ticket)
            self.assertEqual(card.files, {(self.file.name, hashlib.sha256(self.file.read_bytes()).hexdigest())})
            self.assertIn("已确认 2 条", card.text)

    def test_live_room_receipt_only_suppresses_delivered_files_in_that_room(self):
        ticket = SimpleNamespace(thread=self.root.name, event={"event_id": "a" * 48})
        with (patch.object(p.favorites, "owner_ticket", return_value=False),
              patch.object(p.owner_room, "eligible", return_value=True)):
            args = dict(action="send", target="星河", media=[str(self.file)])
            self.request(source="owner_room", args=args)
            self.assertFalse(p.card(ticket).files)
            self.request(source="owner_room", args=dict(args, target="本群"))
            self.assertEqual(p.card(ticket).files,
                             {(self.file.name, hashlib.sha256(self.file.read_bytes()).hexdigest())})
            self.request(source="owner_room", args=args)
            p.clear_card(ticket)
            self.assertIsNone(p.card(ticket))

    def test_lost_receipt_does_not_let_final_media_repeat_an_in_flight_attachment(self):
        media = [dict(filename=str(i), sha256=str(i)*64) for i in (1, 2)]
        first = {("1", "1"*64)}
        # Caption, first file, then second file. Only a posted file is covered.
        self.assertEqual(p._handled_files(dict(state="unknown", sent=0, parts=3), media), set())
        self.assertEqual(p._handled_files(dict(state="unknown", sent=1, parts=3), media), first)
        self.assertEqual(p._handled_files(dict(state="unknown", sent=1, parts=3, code="in_progress"), media), set())
        self.assertEqual(p._handled_files(dict(state="failed", sent=2, parts=3), media), first)
        ticket = SimpleNamespace(thread=self.root.name, event={"event_id": "a" * 48})
        args = dict(action="send", target="owner", request_id="same", media=[str(self.file)])
        self.send.side_effect = [dict(state="unknown", parts=1, sent=0, message="尚在核实"),
                                 dict(state="sent", sent=1, parts=1, action_id="done")]
        for _ in range(2):
            self.request(source="owner_dm", args=args)
        with patch.object(p.favorites, "owner_ticket", return_value=True):
            card = p.card(ticket)
            self.assertNotIn("尚在核实", card.text)
            self.assertEqual(card.text.count("微信已确认发送"), 1)
