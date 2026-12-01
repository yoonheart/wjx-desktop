"""跳题逻辑（问卷星 hasjump / jumpto）与解析期严格校验。

线上样本：https://v.wjx.cn/vm/esYPZA1.aspx
  Q1 年龄：选项1「未满18岁」jumpto=1 —— 实测点下一页后直接出现提交按钮，即「结束」；
  Q2 是否买过：选项1~3 jumpto=3（继续第3题）、选项4 jumpto=5（跳过 3、4）、选项5 jumpto=1（结束）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from wjxdesk.domain.answer import ItemAnswer
from wjxdesk.domain.errors import ParseError
from wjxdesk.domain.strategy import ItemRule, Strategy
from wjxdesk.domain.survey import Gate
from wjxdesk.engine.sampling import generate_sheet
from wjxdesk.protocol.manifest import Manifest
from wjxdesk.protocol.wjx.parse import parse_survey

MANIFEST = Path(__file__).resolve().parents[1] / "wjxdesk" / "protocol" / "wjx" / "manifest.json"

HTML = """
<div class="survey-title">跳题测试</div>
<div class="field ui-field-contain" id="div1" type="3" qid="2" req="1" hasjump="1">
  <div class="topicnumber">1.</div>
  <div class="topichtml">您的年龄是？</div>
  <div class="ui-radio"><input type="radio" value="1" id="q1_1" jumpto="1"><div class="label">未满18岁</div></div>
  <div class="ui-radio"><input type="radio" value="2" id="q1_2"><div class="label">18-24岁</div></div>
</div>
<div class="field ui-field-contain" id="div2" type="3" qid="3" req="1" hasjump="1">
  <div class="topicnumber">2.</div>
  <div class="topichtml">是否买过？</div>
  <div class="ui-radio"><input type="radio" value="1" id="q2_1" jumpto="3"><div class="label">买过</div></div>
  <div class="ui-radio"><input type="radio" value="4" id="q2_4" jumpto="5"><div class="label">陪别人买过</div></div>
  <div class="ui-radio"><input type="radio" value="5" id="q2_5" jumpto="1"><div class="label">没买过</div></div>
</div>
<div class="field ui-field-contain" id="div3" type="3" qid="4" req="1">
  <div class="topicnumber">3.</div>
  <div class="topichtml">最近一次买的时间</div>
  <div class="ui-radio"><input type="radio" value="1" id="q3_1"><div class="label">3个月内</div></div>
</div>
<div class="field ui-field-contain" id="div4" type="3" qid="5" req="1">
  <div class="topicnumber">4.</div>
  <div class="topichtml">购买渠道</div>
  <div class="ui-radio"><input type="radio" value="1" id="q4_1"><div class="label">直播</div></div>
</div>
<div class="field ui-field-contain" id="div5" type="1" qid="6">
  <div class="topicnumber">5.</div>
  <div class="topichtml">还有什么想说的</div>
</div>
"""


def _survey():
    return parse_survey(HTML, Manifest.load(MANIFEST), token="TEST")


def test_jump_to_end_hides_everything_after() -> None:
    survey = _survey()
    assert survey.size == 5

    answers = {1: ItemAnswer(number=1, picks=(1,), scale=1.0)}
    visible = [it.number for it in survey.items if it.is_visible(answers)]
    assert visible == [1], "选了「未满18岁」后不应再作答任何后续题"


def test_jump_forward_skips_the_middle() -> None:
    survey = _survey()
    # Q1 选 2（继续），Q2 选 4（跳过 3、4，从第 5 题继续）
    answers = {
        1: ItemAnswer(number=1, picks=(2,), scale=2.0),
        2: ItemAnswer(number=2, picks=(4,), scale=4.0),
    }
    visible = [it.number for it in survey.items if it.is_visible(answers)]
    assert visible == [1, 2, 5]


def test_jump_option_that_continues_does_not_hide() -> None:
    survey = _survey()
    answers = {
        1: ItemAnswer(number=1, picks=(2,), scale=2.0),
        2: ItemAnswer(number=2, picks=(1,), scale=1.0),   # jumpto=3 = 正常继续
    }
    visible = [it.number for it in survey.items if it.is_visible(answers)]
    assert visible == [1, 2, 3, 4, 5]


def test_sampling_respects_jump() -> None:
    survey = _survey()
    strategy = Strategy(total=1, concurrency=1, items={1: ItemRule(weights=(100.0, 0.0))})
    sheet = generate_sheet(survey, strategy, seed=7, unit=1)
    assert sheet.picks_of(1) == (1,), "第 1 题被固定成选项 1"
    for number in (2, 3, 4, 5):
        assert sheet.get(number) is None or sheet.get(number).is_empty(), (
            f"第 {number} 题被跳转跳过，不该有答案"
        )


def test_unknown_question_type_stops_parsing() -> None:
    html = """
    <div class="field ui-field-contain" id="div1" type="3" qid="2">
      <div class="topicnumber">1.</div><div class="topichtml">正常题</div>
      <div class="ui-radio"><input type="radio" value="1" id="q1_1"><div class="label">A</div></div>
    </div>
    <div class="field ui-field-contain" id="div2" type="10" qid="3">
      <div class="topicnumber">2.</div><div class="topichtml">新题型</div>
    </div>
    """
    with pytest.raises(ParseError) as err:
        parse_survey(html, Manifest.load(MANIFEST))
    message = str(err.value)
    assert "第 2 题" in message and "type=10" in message


def test_question_without_options_stops_parsing() -> None:
    html = """
    <div class="field ui-field-contain" id="div1" type="3" qid="2">
      <div class="topicnumber">1.</div><div class="topichtml">没有选项的单选</div>
    </div>
    """
    with pytest.raises(ParseError) as err:
        parse_survey(html, Manifest.load(MANIFEST))
    assert "没有解析到选项" in str(err.value)


def test_jumped_required_blank_is_not_a_violation() -> None:
    """回归：第 1 题选「未满18岁」后，后面必答填空题被跳过，不该报「必答填空为空」。

    线上事故：强制第 1 题选「未满18岁」后，5 份全部失败，
    原因是 check_blank 没看可见性，把被跳过的 Q11 当成漏填。
    """
    from wjxdesk.engine.constraints import check

    html = """
    <div class="field ui-field-contain" id="div1" type="3" qid="2" req="1" hasjump="1">
      <div class="topicnumber">1.</div><div class="topichtml">年龄</div>
      <div class="ui-radio"><input type="radio" value="1" id="q1_1" jumpto="1"><div class="label">未满18岁</div></div>
      <div class="ui-radio"><input type="radio" value="2" id="q1_2"><div class="label">18岁以上</div></div>
    </div>
    <div class="field ui-field-contain" id="div2" type="3" qid="3" req="1">
      <div class="topicnumber">2.</div><div class="topichtml">买过吗</div>
      <div class="ui-radio"><input type="radio" value="1" id="q2_1"><div class="label">买过</div></div>
    </div>
    <div class="field ui-field-contain" id="div3" type="1" qid="4" req="1">
      <div class="topicnumber">3.</div><div class="topichtml">想到哪些品牌</div>
    </div>
    """
    survey = parse_survey(html, Manifest.load(MANIFEST))
    strategy = Strategy(total=1, concurrency=1, items={1: ItemRule(weights=(100.0, 0.0))})
    sheet = generate_sheet(survey, strategy, seed=11, unit=1)

    assert sorted(sheet.answers) == [1], "只有第 1 题该有答案"
    assert check(survey, sheet) == [], "被跳过的必答填空题不该算违规"


def test_display_logic_relation_shows_only_when_condition_met() -> None:
    """显示逻辑（relation 属性）：条件不满足的题真人看不到，也不该有答案。

    线上样本：https://v.wjx.cn/vm/esYPZA1.aspx
      Q8  relation='2,1;3'     → 第 2 题选 1 或 3 才显示
      Q9  relation='2,1;3|8,2;3' → 两条命中任意一条就显示（竖线是「或」）
    """
    html = """
    <div class="field ui-field-contain" id="div1" type="3" qid="2" req="1">
      <div class="topicnumber">1.</div><div class="topichtml">买过吗</div>
      <div class="ui-radio"><input type="radio" value="1" id="q1_1"><div class="label">买过</div></div>
      <div class="ui-radio"><input type="radio" value="2" id="q1_2"><div class="label">没买过</div></div>
    </div>
    <div class="field ui-field-contain" id="div2" type="3" qid="3" req="1"
         style="display:none;" relation="1,1">
      <div class="topicnumber">2.</div><div class="topichtml">买了哪件</div>
      <div class="ui-radio"><input type="radio" value="1" id="q2_1"><div class="label">A</div></div>
    </div>
    <div class="field ui-field-contain" id="div3" type="3" qid="4" req="1"
         style="display:none;" relation="1,1|2,1">
      <div class="topicnumber">3.</div><div class="topichtml">为什么退</div>
      <div class="ui-radio"><input type="radio" value="1" id="q3_1"><div class="label">不合适</div></div>
    </div>
    """
    survey = parse_survey(html, Manifest.load(MANIFEST))
    assert survey.item(2).display_gates == (Gate(item_number=1, any_of=(1,)),)
    assert len(survey.item(3).display_gates) == 2, "竖线表示「或」，应解析出两条条件"

    assert survey.item(2).is_visible({1: ItemAnswer(number=1, picks=(1,), scale=1.0)})
    assert not survey.item(2).is_visible({1: ItemAnswer(number=1, picks=(2,), scale=2.0)})
    # 第 3 题第二条走不通时，只要第一条满足也该显示
    assert survey.item(3).is_visible({1: ItemAnswer(number=1, picks=(1,), scale=1.0)})
    assert not survey.item(3).is_visible({1: ItemAnswer(number=1, picks=(2,), scale=2.0)})
