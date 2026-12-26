"""Place an intact event history among reproducible, unrelated archive records."""

from random import Random

# Each entry stands alone. The archive namespace is separate from case object IDs.
_RECORDS = (
    (
        "tool",
        "扫描图像中是一件青釉陶瓶，瓶口外翻，瓶肩两侧各有一枚环耳。"
        "正面照片可见两圈细密的水波纹，侧面照片中釉色从浅青逐渐过渡到灰绿。"
        "器底特写旁边放着一把木尺，背景布的边缘带有浅色折痕。",
    ),
    (
        "source",
        "旧车站的建筑图册收录了候车厅与雨棚的立面图。"
        "大厅中央是一排圆拱窗，窗下的长椅沿墙排列，木扶手两端雕有卷草纹。"
        "图册末页还有一张站台的冬季照片，积雪沿着铁轨铺成两条狭长的白带。",
    ),
    (
        "tool",
        "标本影像的背景为浅灰色，左侧是一片展开的椭圆形叶片，主脉两旁分布着细小的侧脉。"
        "右侧的放大图呈现了叶缘的锯齿和叶柄表面的绒毛。"
        "玻璃底板上有几粒浅褐色的种子，轮廓接近水滴形。",
    ),
    (
        "source",
        "河湾地貌图的上半幅描绘了两条支流汇合处的沙洲。"
        "岛上植被以芦苇和低矮灌木为主，东岸是一片细长的滩涂。"
        "图例中的浅蓝色阴影表示季节性积水区域，岸边灰色虚线对应旧渡口附近的石板路。",
    ),
    (
        "tool",
        "织物样片的显微照片显示，经线由深蓝色棉纱组成，纬线夹杂少量淡黄色纤维。"
        "样片中部形成连续的菱形花纹，两侧边缘各有一条窄边。"
        "背面的局部图像还能看见线头交叠处留下的细小绳结。",
    ),
    (
        "source",
        "海边灯塔的旧画册里有一张从防波堤向北拍摄的全景照片。"
        "塔身外侧涂着红白相间的横纹，顶部的玻璃窗映出远处的云层。"
        "近岸礁石之间散落着贝壳碎片，几只海鸟停在岸边木桩的顶端。",
    ),
)


def expand(case: dict, *, position: str, noise: int, seed: int) -> list[dict]:
    """Return fresh public events. Odd middle splits leave one more record after."""
    if position not in ("front", "middle", "back"):
        raise ValueError("position must be front, middle or back")
    if type(noise) is not int or noise < 0:
        raise ValueError("noise must be a nonnegative integer")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")

    events = [
        {"id": event["id"], "kind": event["kind"], "text": event["text"]}
        for event in case["events"]
    ]
    rng = Random(seed)
    records = []
    for index in range(1, noise + 1):
        kind, description = rng.choice(_RECORDS)
        ref = f"馆藏图录第{index}册第{rng.randint(1, 360)}页。"
        records.append({"id": f"n{index}", "kind": kind, "text": ref + description})
    offset = {"front": 0, "middle": noise // 2, "back": noise}[position]
    records[offset:offset] = events
    return records
