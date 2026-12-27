"""Fresh synthetic Han development and separate fixed smoke cases only."""

import json
from dataclasses import dataclass

import pytest

from benchmarks.public_rag.bridge_trial import LocalIndex, Passage
from packages.knowledge.chain_han import rank_han
from packages.knowledge.chain_rank import _terms, rank_chains

CASES = [
    (
        "青禾社的创办人出生在哪座城",
        [
            ("青禾社", "青禾社由沈墨创办，现驻安港。"),
            ("沈墨", "沈墨出生在澄城。"),
            ("安港", "安港下辖金街。"),
            ("金街", "金街设有雨亭。"),
            ("雨亭", "雨亭毗邻白河。"),
            ("展板", "创办人简介。"),
            ("澄城", "澄城有古桥。"),
        ],
        (0, 1),
    ),
    (
        "星藤馆设计者毕业的学校位于哪里",
        [
            ("星藤馆", "星藤馆面向西湖，设计者是陆宁。"),
            ("陆宁", "陆宁毕业于山海学堂。"),
            ("山海学堂", "学校位于东岭。"),
            ("西湖", "西湖连接白堤。"),
            ("白堤", "白堤连接西门。"),
            ("说明", "学校位于哪里是地理题。"),
            ("简介", "介绍设计者。"),
        ],
        (0, 1, 2),
    ),
    (
        "墨泉号所属公司的总部在哪",
        [
            ("墨泉号", "墨泉号所属公司为新澜航运。"),
            ("新澜航运（企业）", "总部设在南屿。"),
            ("资料", "公司总部在哪是常见问题。"),
            ("简报", "所属公司名单。"),
            ("目录", "公司的总部。"),
            ("附录", "企业总部在哪。"),
        ],
        (0, 1),
    ),
    (
        "晓岚和远帆的出版机构分别在哪个城市",
        [
            ("晓岚", "出版机构是春木社。"),
            ("春木社", "地址为池城。"),
            ("远帆", "出版机构是秋石社。"),
            ("秋石社", "地址为岚城。"),
            ("年鉴", "出版机构分别在哪个城市。"),
            ("读者", "晓岚和远帆都是新书。"),
            ("池城", "池城历史悠久。"),
        ],
        (0, 1, 2, 3),
    ),
    (
        "霁川博物馆的设计者还设计了哪座塔",
        [
            ("霁川博物馆", "建筑设计者为姜叶。"),
            ("姜叶", "姜叶是建筑师。"),
            ("海月塔", "海月塔由姜叶设计。"),
            ("姜叶年表", "姜叶参加画展。"),
            ("画展", "画展展出山景。"),
            ("导览", "霁川博物馆的设计者。"),
        ],
        (0, 2),
    ),
    (
        "松台画社创办人的导师出生在哪",
        [
            ("松台画社", "创办人是容山。"),
            ("容山", "容山的导师是邱野。"),
            ("邱野", "出生在江宁。"),
            ("江宁", "江宁出产茶叶。"),
            ("广告", "创办人的导师出生在哪？"),
            ("访谈", "松台画社的展出。"),
        ],
        (0, 1, 2),
    ),
    (
        "苍鹭台主办方的母公司注册地",
        [
            ("活动手册", "苍鹭台主办方为晨梧集团。"),
            ("活动手册", "晨梧集团的母公司为晖海实业。"),
            ("活动手册", "晖海实业注册地为江口。"),
            ("问答", "母公司注册地。"),
            ("注册地", "注册地详见登记簿。"),
            ("登记簿", "登记簿由事务厅保存。"),
        ],
        (0, 1, 2),
    ),
    (
        "鹿港的港务站和北泽的港务站分别归谁管理",
        [
            ("鹿港", "鹿港的港务站是晨站。"),
            ("北泽", "北泽的港务站是暮站。"),
            ("晨站", "归东岸局管理。"),
            ("暮站", "归西岸局管理。"),
            ("港务站", "港务站属于公共设施。"),
            ("公共设施", "公共设施包括泵站。"),
            ("泵站", "泵站服务全市。"),
        ],
        (0, 1, 2, 3),
    ),
]
CASES += [
    (
        "冷杉号的建造厂位于哪个区",
        [
            ("冷杉号", "建造厂为新桥船厂，泊于平港。"),
            ("新桥船厂", "厂址位于荔湾区。"),
            ("平港", "平港的交通依赖轻轨。"),
            ("轻轨", "轻轨经青桥。"),
            ("青桥", "青桥位于内城。"),
            ("船坞", "建造厂名单。"),
        ],
        (0, 1),
    ),
    (
        "山雾谷的观测站使用的传感器由谁生产",
        [
            ("山雾谷", "山雾谷的观测站采用星砂仪。景区另有梅园。"),
            ("设备说明", "星砂仪传感器由百源生产。"),
            ("梅园", "梅园的游客可参观花厅。"),
            ("花厅", "花厅使用的石材来自北丘。"),
            ("北丘", "北丘位于城西。"),
            ("观测站", "观测站分为各种类型。"),
        ],
        (0, 1),
    ),
    (
        "清原的校队队长所学专业",
        [
            ("清原", "清原的校队队长叫闻夏，常在沙坪训练。"),
            ("学生档案", "闻夏所学专业为天文。"),
            ("沙坪", "沙坪的东侧是林场。"),
            ("林场", "林场经营中心在紫石岭。"),
            ("紫石岭", "紫石岭属南麓。"),
            ("校队", "校队又称代表队。"),
        ],
        (0, 1),
    ),
    (
        "银溪站的站长出生地",
        [
            ("银溪站", "站长为赵泉，本站连接东关。"),
            ("地方志", "赵泉出生地为林县。"),
            ("东关", "东关有高台。"),
            ("高台", "高台靠近南门。"),
            ("南门", "南门建于宋代。"),
            ("站长", "站长是车站管理者。"),
        ],
        (0, 1),
    ),
]
CHECKS = [
    (
        "云绣剧团的编导就读的院校在哪座镇",
        [
            ("云绣剧团", "编导是余西，驻地为龙塘。"),
            ("余西", "毕业于国风艺校。"),
            ("国风艺校", "学校在玉溪镇。"),
            ("龙塘", "龙塘设有风雨桥。"),
            ("风雨桥", "风雨桥横跨碧池。"),
            ("指南", "院校在哪座镇？"),
        ],
        (0, 1, 2),
    ),
    (
        "澜舟所长的获奖作品叫什么",
        [
            ("澜舟", "所长是夏陶。"),
            ("白石集", "由夏陶编写，曾获奖。"),
            ("所长", "研究所的领导。"),
            ("作品", "作品的含义。"),
            ("奖项", "获奖作品公示。"),
            ("夏陶", "夏陶的生日在四月。"),
        ],
        (0, 1),
    ),
    (
        "《春岳》与《月亭》的插画师各来自哪里",
        [
            ("春岳", "插画师：季阳。"),
            ("季阳", "来自和县。"),
            ("月亭", "插画师：齐静。"),
            ("齐静", "来自宜州。"),
            ("插画师", "插画师是一种职业。"),
            ("汇编", "春岳与月亭的插画师各来自哪里。"),
        ],
        (0, 1, 2, 3),
    ),
    (
        "荷江实验室制造的设备工作温度",
        [
            ("手册", "荷江实验室制造了雨光探头。"),
            ("手册", "雨光探头工作温度为零度。"),
            ("工作温度", "工作温度的定义见术语表。"),
            ("术语表", "术语表参考标准。"),
            ("标准", "标准由协会制订。"),
            ("帮助", "设备工作温度。"),
        ],
        (0, 1),
    ),
    (
        "问：霜华队主场所在城市的市树是哪种植物",
        [
            ("霜华队", "主场在方塘球场。"),
            ("方塘球场", "地处叶城。"),
            ("叶城", "市树为柏树。"),
            ("地方志", "城市的市树是哪种植物。"),
            ("霜华队年报", "霜华队主场收入统计。"),
            ("主场", "主场可以承办赛事。"),
        ],
        (0, 1, 2),
    ),
    (
        "青槐岛的灯塔设计者的家乡",
        [
            ("青槐岛", "岛上有白灯塔和南码头。"),
            ("白灯塔", "设计者为徐丰。"),
            ("人物录", "徐丰的家乡在塔湾。"),
            ("南码头", "可乘船前往长山。"),
            ("长山", "长山种茶。"),
            ("灯塔", "灯塔设计者的职责。"),
        ],
        (0, 1, 2),
    ),
]


def _pool(docs):
    return [Passage(f"opaque-{n}", *doc) for n, doc in enumerate(docs)]


@pytest.mark.parametrize("question, docs, needed", CASES)
def test_development_coverage_and_key_independence(question, docs, needed):
    pool = _pool(docs)
    ranked = rank_han(question, LocalIndex(pool))
    assert all(pool[i] in ranked for i in needed)
    assert len(ranked) <= 4
    renamed = [Passage(str(i) * 30, *doc) for i, doc in enumerate(reversed(docs))]
    other = rank_han(question, LocalIndex(renamed))
    assert [(p.title, p.body) for p in ranked] == [(p.title, p.body) for p in other]


@pytest.mark.parametrize("question, docs, needed", CASES[-4:])
def test_incidental_walk_displaces_lexical_support(question, docs, needed):
    pool = _pool(docs)
    idx = LocalIndex(pool)
    assert all(pool[i] in idx.rank(question)[:4] for i in needed)
    old = rank_chains(question, idx, limit=4, max_hops=4, max_bytes=4000)
    assert not all(pool[i] in old for i in needed)


def test_short_bridge_and_same_heading():
    assert _terms("赵泉") == {"赵泉"}
    docs = [("手册", "蓝月社负责人是赵泉。"), ("手册", "赵泉出生地为东镇。")]
    pool = _pool(docs)
    index = Stub(pool, pool[:1])
    assert rank_han("蓝月社负责人出生地", index) == pool
    assert rank_han("蓝月社负责人出生地", index, max_hops=1) == pool[:1]


class Stub:
    def __init__(self, pool, hits):
        self.lookup = {str(n): p for n, p in enumerate(pool)}
        self.hits = hits

    def rank(self, question):
        return self.hits


def test_walk_direction_and_depth():
    pool = _pool(
        [
            ("南灯社", "将作品交给岚川。"),
            ("岚川", "受聘于竹海馆。"),
            ("竹海馆", "馆长姓名见公告。"),
            ("旧闻", "南灯社举行年会。"),
        ]
    )
    idx = Stub(pool, pool[:1])
    for depth in (1, 2, 3):
        assert rank_han("南灯社", idx, max_hops=depth) == pool[:depth]
    assert rank_han("南灯社的年会", idx, max_hops=2) == [pool[0], pool[1], pool[3]]


@dataclass(frozen=True, slots=True)
class Text:
    title: str
    body: str


def test_local_only_single_char_no_keys_and_byte_boundary():
    doc = Text("花茶", "春季采摘。")
    idx = Stub([doc], [])
    data = [{"id": "P00", "title": doc.title, "body": doc.body}]
    size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())
    assert rank_han("茶", idx, 4, 4, size)[0] is doc
    assert rank_han("茶", idx, max_bytes=size - 1) == []
    assert rank_han("石", idx) == []


def test_foreign_and_duplicate_hits_are_rejected_and_copies_use_original():
    doc = Text("青台", "位于泉山。")
    copy = Text(doc.title, doc.body)
    assert rank_han("青台", Stub([doc], [copy]))[0] is doc
    with pytest.raises(ValueError):
        rank_han("青台", Stub([doc], [Text("泉山", "不可补入")]))
    with pytest.raises(ValueError):
        rank_han("青台", Stub([doc, copy], []))
    with pytest.raises(ValueError):
        rank_han("青台", Stub([doc, Text("松树", "年轮")], [doc, copy]))


@pytest.mark.parametrize("kwargs", [dict(limit=True), dict(max_hops=9), dict(max_bytes=65537)])
def test_invalid_bounds(kwargs):
    with pytest.raises(ValueError):
        rank_han("茶", Stub([Text("茶", "茶")], []), **kwargs)


SMOKE = [
    (
        "雪原号发动机制造商的总部城市",
        [
            ("雪原号", "发动机来自晨光机械，停泊在千沙。"),
            ("晨光机械", "总部城市为嘉湖。"),
            ("千沙", "千沙通往古道。"),
            ("古道", "古道毗邻山门。"),
            ("山门", "山门附近有钟楼。"),
            ("报道", "制造商的总部城市排名。"),
        ],
        (0, 1),
    ),
    (
        "墨池桥与龙吟阁的设计师分别出生于哪里",
        [
            ("墨池桥", "设计师为杨丘。"),
            ("龙吟阁", "设计师为陶金。"),
            ("杨丘", "出生于远山。"),
            ("陶金", "出生于白县。"),
            ("设计师", "设计师可以参与竞赛。"),
            ("园林", "墨池桥与龙吟阁的景观。"),
        ],
        (0, 1, 2, 3),
    ),
    (
        "红崖剧院首演的剧目改编自哪本书",
        [
            ("年记", "红崖剧院首演剧目为江雪夜。"),
            ("评论", "江雪夜改编自北国纪事。"),
            ("剧目", "剧目的分类。"),
            ("改编", "改编自哪本书需要参考原作。"),
            ("原作", "原作的范围。"),
            ("舞台", "红崖剧院首演的舞台。"),
        ],
        (0, 1),
    ),
    (
        "金盏杯冠军所在俱乐部的教练是谁",
        [
            ("金盏杯", "冠军是白帆。"),
            ("白帆", "现效力于春雷竞技。"),
            ("春雷竞技", "教练是于涛。"),
            ("冠军", "冠军也叫第一名。"),
            ("宣传", "俱乐部的教练是谁。"),
            ("赛历", "金盏杯冠军所在俱乐部的历史。"),
        ],
        (0, 1, 2),
    ),
    (
        "河西港引航员就读的学校位于哪个市",
        [
            ("河西港", "引航员叫董双。"),
            ("董双", "曾在新源学院就读。"),
            ("新源学院（航海）", "校址位于平山市。"),
            ("新闻", "引航员就读的学校位于哪个市。"),
            ("河西", "河西港引航员公示。"),
            ("学校", "学校的种类。"),
        ],
        (0, 1, 2),
    ),
    (
        "丘木出版社的主编还负责哪份报刊",
        [
            ("丘木出版社", "主编是何沐。"),
            ("文风报", "何沐负责该报刊。"),
            ("何沐", "何沐曾住在云台。"),
            ("云台", "云台产莲子。"),
            ("主编", "主编是职务名。"),
            ("行业", "出版社的主编还负责哪份报刊。"),
        ],
        (0, 1),
    ),
]


def test_synthetic_summary():
    # CHECKS became development cases after the first diagnostic run.
    for group in (CASES, CHECKS, SMOKE):
        counts = [0, 0, 0]
        for question, docs, needed in group:
            pool = _pool(docs)
            index = LocalIndex(pool)
            results = (
                index.rank(question)[:4],
                rank_chains(question, index, limit=4, max_hops=4, max_bytes=4000),
                rank_han(question, index),
            )
            for i, ranked in enumerate(results):
                assert set(ranked) <= set(pool)
                assert len(ranked) == len(set(ranked)) <= 4
                records = [
                    {"id": f"P{n:02d}", "title": p.title, "body": p.body}
                    for n, p in enumerate(ranked)
                ]
                assert (
                    len(json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode())
                    <= 4000
                )
                counts[i] += all(pool[j] in ranked for j in needed)
        print("synthetic", len(group), "BM25 / chain / Han", counts)
        if group is CHECKS:
            assert counts[2] >= 5
