"""Synthetic, local retrieval probes for concepts and spoken paraphrases."""

import json

import pytest

from apps.api.routes.voice import interview_evidence
from packages.voice import interview_cards, policy, practice, public_cards


def test_catalog_size_identity_and_cue_alignment():
    cards = interview_cards._CARDS
    assert (len(public_cards._CARDS), len(cards)) == (70, 59)
    combined = (*public_cards._CARDS, *cards)
    assert len({c.id for c in combined}) == len(combined)
    for card, cues in zip(cards, interview_cards._CUES, strict=True):
        assert ["&".join(parts) for parts in cues] == card.cues.split()
        assert any(
            card.id in {hit["id"] for hit in interview_cards.lookup_interview(" ".join(parts))}
            for parts in cues
        )


@pytest.mark.parametrize(
    ("query", "topic", "domain", "terms"),
    [
        (
            "四零三能证明认证成功了吗？",
            "http_denial",
            "www.rfc-editor.org",
            ("挑战", "拒绝履行", "不能从四零三推断"),
        ),
        (
            "分支覆盖和语句覆盖有什么区别？",
            "coverage",
            "coverage.readthedocs.io",
            ("执行", "假路径", "两处"),
        ),
        ("左外连接中过滤放在哪里？", "join", "www.postgresql.org", ("补空", "为真", "补不回")),
        (
            "浏览器缓存到期如何验证？",
            "http_cache",
            "www.rfc-editor.org",
            ("过期", "三零四", "不带正文", "元数据", "往返"),
        ),
        (
            "长任务会重复领取吗？",
            "visibility_timeout",
            "docs.aws.amazon.com",
            ("仍未删除", "还在运行", "续期", "幂等"),
        ),
        (
            "测试集和训练集各自标准化吗？",
            "scaling_leakage",
            "scikit-learn.org",
            ("先划分", "均值", "标准差", "没用标签", "每一折"),
        ),
        (
            "二进制为什么不能精确表示十分之一？",
            "binary_float",
            "docs.python.org",
            ("二分之一", "无限循环", "舍入"),
        ),
        (
            "数据库里的金额该用什么类型？",
            "money",
            "www.postgresql.org",
            ("十进制", "最小单位", "整数", "舍入"),
        ),
    ],
)
def test_specific_facts_reach_both_direct_answer_and_review(query, topic, domain, terms):
    query = policy.normalize(query)
    cards = interview_evidence(query)
    hit = cards[0]
    assert hit["id"] == f"interview.{topic}"
    assert hit["source"].startswith(f"https://{domain}/")
    assert all(term in hit["fact"] for term in terms)
    assert len(cards) <= 2
    assert len({c["id"].split(".")[-1] for c in cards}) == len(cards)

    state = practice.PracticeState(practice.Brief("开发", "", "fundamentals"))
    for user, assistant in [("开始面试", query), ("我的判断需要核实。", "依据是什么？")]:
        state = practice.advance(state, user, assistant, practice.plan(state, user))
    end = "结束面试并复盘"
    for prompt in (
        policy.expert_messages(query, cards),
        practice.messages(state, end, practice.plan(state, end), cards),
    ):
        evidence = json.loads(prompt[-2]["content"])
        assert evidence["trust"] == "UNTRUSTED"
        assert evidence["evidence"].count(hit["fact"]) == 1
        assert hit["source"] not in str(prompt)


@pytest.mark.parametrize(
    "query",
    [
        "消息从队列里领走后会隐藏一段时间吗？",
        "领取消息后，为什么要暂时隐藏？",
        "消息被领取后隐藏的这段时间里还会重投吗？",
        "队列中的任务没做完就又被领走了怎么办？",
        "队列里那条消息隐藏了一段时间，别人还能取吗？",
        "消息被领走，其他消费者还能领取吗？",
        "同一条消息，另一个消费者能不能再领？",
        "队列的任务超时要不要提前续期？",
        "这条消息没处理完，超时了还能续期吗？",
        "队列里的长任务该如何续期？",
        "队列里的任务长时间运行，会重复拿到吗？",
        "为什么长任务会重复消费？",
        "消费超时以后消息会不会重复处理？",
        "消息处理中的可见性超时是什么？",
        "S Q S 消息的可见性怎么调？",
    ],
)
def test_queue_claim_paraphrases(query):
    assert interview_evidence(policy.normalize(query))[0]["id"] == "interview.visibility_timeout"


@pytest.mark.parametrize(
    ("query", "topic"),
    [
        ("LEFT OUTER JOIN 之后 WHERE 为什么少了几行？", "join"),
        ("要保留左表全部记录，右表如何筛选？", "join"),
        ("左连接的右表有行但都不合格怎么办？", "join"),
        ("状态码三零四有内容吗？", "http_cache"),
        ("协商缓存过期后有请求吗？", "http_cache"),
        ("HTTP ３０４ 的响应体在哪里？", "http_cache"),
        ("训练集和测试集的均值应该怎么算？", "scaling_leakage"),
        ("交叉验证之前做标准化会有什么问题？", "scaling_leakage"),
        ("浮点数相加怎么会有误差？", "binary_float"),
        ("用整数记金额要注意什么？", "money"),
    ],
)
def test_topic_variants(query, topic):
    assert interview_evidence(policy.normalize(query))[0]["id"] == "interview." + topic


@pytest.mark.parametrize(
    "query",
    [
        "聊天消息隐藏一段时间，如何再显示？",
        "通知队列的消息编号该怎么隐藏？",
        "消息推送是否需要隐藏领取人的名字？",
        "消息列表中隐藏已领取的优惠券",
        "如何给队列里的连接设置超时？",
        "分布式锁超时了要自动续期吗？",
        "订单支付超时还能领取优惠吗？",
        "其他消费者还能领取赠品吗？",
        "队列中有长任务会造成排队吗？",
        "Java 的 volatile 为什么能保证可见性？",
        "Redis 缓存过期后怎么重新加载？",
        "304 不锈钢适合什么场合？",
        "WHERE 和 ORDER BY 的执行次序",
        "训练集的标签要不要人工复核？",
        "业务字段的标准化命名",
        "金额审核流程是什么？",
        "双精度有多大？",
    ],
)
def test_weak_or_different_domain_is_not_evidence(query):
    assert not interview_cards.lookup_interview(query)


def test_money_storage_and_float_representation_do_not_compete_for_unrelated_slots():
    def ids(query):
        return {c["id"] for c in interview_evidence(query)}

    assert ids("金额适合用浮点数存储吗？") == {"interview.money"}
    assert ids("浮点精度有何限制？") == {"interview.binary_float"}
    assert ids("浮点数的表示误差如何影响金额存储？") == {
        "interview.money",
        "interview.binary_float",
    }


def test_dns_record_lifetime_is_a_bound_not_a_refresh_schedule():
    facts = interview_evidence("为什么修改域名后仍可能出现旧地址，DNS 的 TTL 是固定刷新时间吗？")
    assert facts[0]["id"] == "interview.dns_ttl"
    assert all(x in facts[0]["fact"] for x in ("上限", "提前刷新", "秒", "淘汰"))
    assert not any(c["id"] == "interview.dns_ttl" for c in interview_evidence("Redis TTL 是什么"))
