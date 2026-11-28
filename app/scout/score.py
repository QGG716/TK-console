"""打分：以 mmu 的人设作系统提示，按 personas/mmu.yaml 的 taste 给五项分数，再写一句中文的收藏理由。

每项 0–20 分，总分由代码相加（不用模型自己报的总分）。使用者最近改过的分类会作为样例附在提示里。
有本地文件并且拆解过的视频，会把关键帧和口播一起交给模型；否则只有文案和数据。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, create_model

from app.config import Persona
from app.db.models import LABEL_COMMERCE, LABEL_VIRAL
from app.llm import LLMClient
from app.llm.fake import DEFAULT_RESPONDERS, FakeCall
from app.sources import VideoCandidate

from .classify import Classification

ITEM_MAX = 20
LABEL_NAMES = {LABEL_VIRAL: "爆款", LABEL_COMMERCE: "带货", "rejected": "不该收藏"}


@dataclass
class Scored:
    scores: dict[str, int]  # taste 的每一项 → 0–20
    reason: str

    @property
    def total(self) -> int:
        return sum(self.scores.values())


@dataclass
class Correction:
    """使用者改过的一次分类，作为样例附进提示。"""

    caption: str
    author: str
    was: str  # mmu 当时的分类
    now: str  # 使用者改成的分类；rejected 表示不该收藏
    score: int


@lru_cache(maxsize=4)
def _schema(taste: tuple[tuple[str, str], ...]) -> type[BaseModel]:
    fields = {
        name: (int, Field(ge=0, le=ITEM_MAX, description=f"{text}。0–{ITEM_MAX} 的整数"))
        for name, text in taste
    }
    fields["reason"] = (str, Field(description="一句中文的收藏理由，用 mmu 自己的口吻，说清楚这条为什么值得（或不值得）收藏"))
    return create_model("ScoreCard", **fields)


def scorecard_schema(persona: Persona) -> type[BaseModel]:
    """按人设里的 taste 生成让模型填的结构：五项分数加一句理由。"""
    return _schema(tuple(persona.taste.items()))


def system_prompt(persona: Persona) -> str:
    lines = [
        f"你是 {persona.name}，住在 {persona.location}，日常用的语言是 {persona.language}。",
        f"你每天刷 TikTok 上的宠物内容（{persona.niche}：狗、猫、小宠），用美国养宠人的眼光挑视频。",
        "你在帮一位把宠物用品卖到美国的卖家选参考视频：带货视频看它怎么把产品卖出去，爆款视频看它怎么让人停下来看完。",
        "卖家之后会用自己的人、宠物和产品翻拍，所以“普通家庭能不能拍出来”很重要。",
        "",
        f"请给视频打分，共五项，每项 0–{ITEM_MAX} 分：",
    ]
    lines += [f"- {name}：{text}" for name, text in persona.taste.items()]
    lines += [
        "",
        "要求：",
        "- 只依据给你的材料打分。只有文案和数据、没有画面时，按文案和数据能看出来的打，不要脑补画面。",
        "- 分数要拉开差距：一般的给 10 分上下，真的好才给 16 分以上。",
        "- 理由用简体中文写一句，是你本人的口吻，具体说这条视频，不要套话。",
    ]
    return "\n".join(lines)


def _number(value: int | None) -> str:
    return f"{value:,}" if value is not None else "没有数据"


def user_prompt(
    candidate: VideoCandidate,
    classification: Classification,
    corrections: Sequence[Correction] = (),
    transcript: str = "",
    has_images: bool = False,
) -> str:
    lines = [
        f"链接：{candidate.url}",
        f"作者：@{candidate.author_handle}",
        f"文案：{candidate.caption!r}",
        f"时长：{candidate.duration:.0f} 秒" if candidate.duration else "时长：没有数据",
        f"播放 {_number(candidate.plays)} · 点赞 {_number(candidate.likes)} · "
        f"评论 {_number(candidate.comments)} · 分享 {_number(candidate.shares)}",
    ]
    if classification.engagement is not None:
        lines.append(f"互动率：{classification.engagement:.1%}")
    if candidate.linked_product:
        lines.append(f"挂的商品：{candidate.linked_product!r}，关联销量 {_number(candidate.units_sold)}")
    else:
        lines.append("没有挂商品")
    if classification.label:
        hot = "（同时达到爆款线）" if classification.hot else ""
        lines.append(f"按数据的分类：{LABEL_NAMES[classification.label]}{hot}")
    if has_images:
        lines.append("上面的图是这条视频的关键帧，按时间顺序。")
    if transcript:
        lines.append(f"口播转写：{transcript!r}")
    if corrections:
        lines += ["", "卖家最近改过你的几次判断，打分时参考他的口味："]
        for item in corrections:
            was = LABEL_NAMES.get(item.was, item.was)
            now = "认为不该收藏" if item.now == "rejected" else f"改成了{LABEL_NAMES.get(item.now, item.now)}"
            lines.append(f"- {item.caption!r}（@{item.author}）：你给了 {item.score} 分并归为{was}，卖家{now}")
    lines += ["", "请打分并写一句收藏理由。"]
    return "\n".join(lines)


def score_video(
    llm: LLMClient,
    persona: Persona,
    candidate: VideoCandidate,
    classification: Classification,
    *,
    corrections: Sequence[Correction] = (),
    images: Sequence[Path] = (),
    transcript: str = "",
    model: str | None = None,
) -> Scored:
    card = llm.complete_json(
        system=system_prompt(persona),
        prompt=user_prompt(candidate, classification, corrections, transcript, has_images=bool(images)),
        schema=scorecard_schema(persona),
        images=list(images),
        model=model,
    )
    data = card.model_dump()
    reason = str(data.pop("reason")).strip()
    return Scored(scores={name: int(data[name]) for name in persona.taste}, reason=reason)


def _fake_scorecard(call: FakeCall) -> dict:
    """假模型的演示回答：每项 10–20 分，由提示词决定（同一条视频每次分数一样）。不代表任何判断。"""
    digest = hashlib.sha256(call.prompt.split("\n", 1)[0].encode("utf-8")).digest()
    names = [name for name in call.schema.model_fields if name != "reason"]
    data: dict = {name: 10 + digest[i] % 11 for i, name in enumerate(names)}
    data["reason"] = "（假）假模型随手给的分，换成真模型后才是 mmu 的判断"
    return data


DEFAULT_RESPONDERS["ScoreCard"] = _fake_scorecard
