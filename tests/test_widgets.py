import base64

from app.widgets import embed_widgets, split_images, widget_text
from tests.test_collect import handed_off

CARD = """<card gap={3}>
  {#each [{n:"2배",title:"개별 업무 가속",c:"#94A3B8"}] as item}
    <title color={item.c}>{item.n}</title>
  {/each}
  <caption>개념적 모델이다.</caption>
</card>"""
BODY = f"""# 제목

<row align=start>
  <AsyncImage query="portrait"/>
  <text>약력</text>
</row>

본문 <b>그대로</b>

```html
<card>코드 예시</card>
```

{CARD}
"""


def test_widgets_become_images_in_order():
    body, used, total = embed_widgets(BODY, {0: "assets/j/widget-01.png", 1: "assets/j/widget-02.png"})
    assert (used, total) == (2, 2)
    assert body.index("widget-01") < body.index("본문 <b>그대로</b>") < body.index("widget-02")
    assert "AsyncImage" not in body and "<card>코드 예시</card>" in body
    kinds = [k for k, _ in split_images(body)]
    assert kinds == ["md", "image", "md", "image"]


def test_missing_or_mismatched_images_fall_back_to_readable_text():
    body, used, total = embed_widgets(BODY, {0: "assets/j/widget-01.png", 4: "assets/j/widget-05.png"})
    assert (used, total) == (0, 2)
    assert "> 약력" in body and "> 개별 업무 가속" in body and "개념적 모델이다." in body
    assert "<row" not in body and "#each" not in body and "94A3B8" not in body
    assert widget_text(CARD).split("\n")[:2] == ["2배", "개별 업무 가속"]


def test_collect_saves_captured_widgets_next_to_the_summary(scheduler, clock, config):
    job = handed_off(scheduler)
    clock.advance(config.collect_delay_seconds)
    task = scheduler.collector.next_task()
    assert task["capture"] is True
    png = base64.b64encode(b"\x89PNG-data").decode()
    scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "complete": True, "markdown": BODY,
        "widgets": [{"index": 0, "png": png}, {"index": 1, "error": "없음"}]})
    path = scheduler.db.get_job(job.id).result_path
    text = open(path).read()
    assert f"![위젯 1](assets/{job.id}/widget-01.png)" in text and "> 개별 업무 가속" in text
    assert (config.summaries_dir / "경제 채널" / "assets" / job.id / "widget-01.png").read_bytes() == b"\x89PNG-data"


def test_inline_widget_code_is_removed_from_text():
    body, _, _ = embed_widgets('''{@body const [a,setA]=DIL.useState("90")}
{@body const items=[
  {x: 1},
]}
규모다. <Cite refs={["turn1search0"]}/>
| 20조 | <badge color="success">일치</badge> |
<Entity value="팀 스콧" category="p"/> 의원''', {})
    assert body.split("\n") == ["규모다.", "| 20조 | 일치 |", "팀 스콧 의원"]


def test_widget_count_mismatch_never_places_images(scheduler, clock, config):
    job = handed_off(scheduler)
    clock.advance(config.collect_delay_seconds)
    task = scheduler.collector.next_task()
    png = base64.b64encode(b"\x89PNG-data").decode()
    scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "complete": True, "markdown": BODY,
                                                              "widgets": [{"index": 0, "png": png}]})
    assert "![위젯" not in open(scheduler.db.get_job(job.id).result_path).read()
    assert not (config.summaries_dir / "경제 채널" / "assets" / job.id).exists()


def test_text_like_tags_do_not_shift_widget_images():
    body, used, total = embed_widgets("<caption>설명</caption>\n<list>\n  <text>항목</text>\n</list>\n<divider/>\n" + CARD,
                                      {0: "assets/j/widget-01.png"})
    assert (used, total) == (1, 1)
    assert "설명" in body and "- 항목" in body and "![위젯 1]" in body
