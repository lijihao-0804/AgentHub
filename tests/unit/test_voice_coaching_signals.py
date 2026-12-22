"""Synthetic speech only. Missing signals are intentional abstentions."""

import pytest

from packages.voice.coaching_signals import signals


@pytest.mark.parametrize(
    ("source", "probe"),
    [
        ("我负责剧团巡演的服装调度。", "服装调度的排班冲突如何解决？"),
        ("仓库负责冷链运输", "你如何验证冷链运输的温度记录？"),
        ("患者出院后安排随访", "随访的样本量如何确定？"),
        ("我用业务编号去重。", "去重和本地更新在同一事务里吗？"),
        ("数据落在 M Y S Q L。", "为什么选择MySQL？"),
        ("县城池的拒绝策略", "线程池的拒绝策略如何验证？"),
        ("我调整了Ｃ＋＋编译参数", "C++ 的编译参数有哪些？"),
        ("我们使用 Kafka", "Why did you choose Kafka?"),
        ("我抽样复核了三批药品冷链记录", "药品冷链的抽检依据是什么？"),
    ],
)
def test_current_speech_or_material(source, probe):
    for result in (signals(source, probe), signals("请开始", probe, material=source)):
        assert result["coaching_relevant"] is True
        assert "coaching_repeat" not in result
        assert all(type(value) is bool for value in result.values())


@pytest.mark.parametrize(
    ("source", "probe"),
    [
        ("我负责这个项目的开发", "这个项目里你具体负责什么？"),
        ("请开始面试", "你如何验证数据库索引？"),
        ("我使用MySQL", "SQL是什么？"),
        ("我用C++实现", "C#如何验证事务？"),
        ("我负责HTTP网关", "HTTPS如何验证证书？"),
        ("我不知道", "你不知道怎么做吗？"),
        ("我是做capital管理的", "请问API是什么？"),
        ("我只负责订单", "你怎么定位线程池的故障？"),
        ("具体工作就是负责设计", "你主要负责哪些工作？"),
        ("我用Redis做缓存", "复盘如下。你可以补充Redis缓存的证据。"),
    ],
)
def test_no_shared_topic_from_padding_substrings_or_previous(source, probe):
    assert "coaching_relevant" not in signals(source, probe, previous=probe)


@pytest.mark.parametrize(
    ("previous", "probe"),
    [
        ("你当时怎么验证补货效果？", "请问你如何验证补货效果?"),
        ("为何选择redis?", "好的，为什么选择Ｒｅｄｉｓ？"),
        ("你主要负责哪个模块？", "你具体负责哪个模块？"),
        ("请介绍你的职责。", "请介绍你的职责。"),
    ],
)
def test_explicit_repeat(previous, probe):
    assert signals("", probe, previous)["coaching_repeat"] is True


@pytest.mark.parametrize(
    ("previous", "probe"),
    [
        ("你为何选择 Redis？", "你为何不选择 Redis？"),
        ("为什么把间隔设为10秒？", "为什么把间隔设为100秒？"),
        ("你为何改用关系数据库？", "你如何验证关系数据库的性能？"),
        ("发货时如何核对收件人？", "退款时如何核对收件人？"),
    ],
)
def test_shared_form_is_not_a_repeat(previous, probe):
    assert signals("请继续", probe, previous).get("coaching_repeat") is not True


@pytest.mark.parametrize(
    "probe",
    [
        "为何选择批量补传而不是逐条补传？",
        "如何验证分诊的效果？",
        "你用什么证据定位慢查询？",
        "你如何权衡库存成本和缺货率？",
        "如果断网补传失败，你怎么处理？",
        "排班调整前的基线是什么？",
    ],
)
def test_depth(probe):
    result = signals("请继续", probe, "你在团队里负责什么？")
    assert result["coaching_depth"] is True
    assert result["coaching_repeat"] is False


def test_no_credit_for_broad_generic_openers():
    assert signals("", "你负责什么？") == {"coaching_depth": False}
    assert signals("", "什么是事务？") == {"coaching_depth": False}
    assert signals("", "什么是唯一约束？") == {"coaching_depth": False}
    assert signals("", "为什么？") == {}
    assert signals("", "你想聊聊吗？") == {}
    assert signals("", "你负责什么？为何选择缓存？") == {}


@pytest.mark.parametrize(
    "speech",
    [
        "我用业务编号做去重，用唯一索引拦截重试。",
        "我用慢查询日志定位耗时最高的语句。",
        "我们在仓库抽检了三批货品。",
        "我走访了十二家门店，对比了补货记录。",
        "我把排班从两班改成三班，等待降到15分钟。",
        "上线后对比了两个版本，P99 从180ms降到60ms。",
        "我用订单号做去重。",
        "我们把门店平均等候时间降低了百分之二十。",
    ],
)
def test_practice_from_latest_speech_even_on_final_summary(speech):
    assert signals(speech, "今天的面试到此结束。") == {"coaching_practical": True}


@pytest.mark.parametrize(
    "speech",
    [
        "你好",
        "开始模拟面试",
        "我负责后端",
        "我做了很多项目。",
        "结束面试并复盘",
        "我有三年工作经验",
        "2024年开始。",
        "假如我用日志定位故障，我会先看错误码。",
        "我计划抽检十批物料。",
        "我没有用日志定位过故障。",
        "如何通过日志定位故障？",
        "他说“我抽查了三十份问卷”。",
        "我知道压测是什么。",
        "我需要压测。",
        "我负责压测。",
        "我不负责排查日志。",
        "告诉我怎么核对一百份问卷",
        "同事说我抽查了三十份问卷。",
        "我未参与抽查十五家门店。",
    ],
)
def test_no_practice_from_other_fields_or_hypotheticals(speech):
    claim = "我抽查了三十份问卷。"
    assert "coaching_practical" not in signals(speech, claim, claim, claim)


def test_explicit_denial():
    assert signals("我没有做过。", "") == {"coaching_practical": False}


def test_invalid_inputs_stateless_no_echo_or_carryover():
    assert signals(None, None, None, None) == {}
    assert signals("我抽查了三份问卷。" * 1000, "你怎么验证？" * 2000) == {}
    args = ("我对比了数据库的执行计划。", "如何验证数据库索引？", "你主要负责什么？")
    result = signals(*args)
    assert result == dict(
        coaching_repeat=False, coaching_relevant=True, coaching_practical=True, coaching_depth=True
    )
    assert signals("", "") == {}
    assert signals(*args) == result
