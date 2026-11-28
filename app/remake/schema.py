"""翻拍用到的数据结构：片段标签、edit_plan.json（SPEC 第 7 节）、文案、以及让模型填写的几个结构。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.storyboard.schema import ShotSize

Crop = Literal["9:16-center", "9:16-left", "9:16-right", "9:16-top", "9:16-bottom"]
CROPS: tuple[str, ...] = ("9:16-center", "9:16-left", "9:16-right", "9:16-top", "9:16-bottom")

Quality = Literal["好", "一般", "差"]

SPEED_MIN, SPEED_MAX = 0.5, 2.0  # 变速范围，也是 ffmpeg atempo 一次能处理的范围

FILL_RESHOOT = "reshoot"
FILL_AI = "ai"
ORIGIN_FOOTAGE = "footage"
ORIGIN_AI = "ai"


# ── 素材片段的标签（模型看三帧后填）──


class SegmentTags(BaseModel):
    who: str = Field(description="谁在画面里：人、宠物（什么动物）、产品，一句中文；画面里没有主体就写“空镜”")
    action: str = Field(description="在做什么，一句中文，具体到动作")
    product_visible: bool = Field(description="要卖的产品是否出现在画面里")
    shot_size: ShotSize = Field(description="景别")
    quality: Quality = Field(description="画质：好＝清晰稳定、曝光正常；一般＝能用但有瑕疵；差＝虚焦、过暗、严重抖动，不建议用")
    quality_note: str = Field(description="画质有问题时写明是什么问题；没问题留空字符串")


# ── 规划：模型给的方案 ──


class Assignment(BaseModel):
    """模型为分镜里的一个镜头给出的安排：用哪段素材，或者这是一个缺口。"""

    shot: int = Field(description="分镜里的镜头序号")
    segment_id: int | None = Field(description="选用的素材片段编号；没有合适的素材就填 null，这个镜头算缺口")
    in_point: float | None = Field(description="入点：从素材文件的第几秒开始用，要落在该片段所在的连续镜头之内；缺口填 null")
    speed: float = Field(description="变速，1.0 是原速，范围 0.5–2.0；没有特别理由就用 1.0")
    crop: Crop = Field(description="横拍素材裁成竖屏时保留哪一部分；竖拍素材用 9:16-center")
    reason: str = Field(description="为什么这样选，一句中文")
    gap_need: str = Field(description="缺口才填：要补拍什么，写明拍什么、多长、什么机位，一句中文；不是缺口留空字符串")
    gap_ai_prompt: str = Field(
        description="缺口才填，而且只在这个镜头不出现产品、又是空镜 / 转场 / 氛围画面时才填："
        "给视频生成模型的英文提示词，不能提到产品。其余情况留空字符串"
    )


class PlanProposal(BaseModel):
    assignments: list[Assignment] = Field(description="分镜里的每个镜头各一条，按镜头序号排")


# ── edit_plan.json ──


class TimelineItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    shot: int = Field(ge=1)
    origin: Literal["footage", "ai"]
    asset: str  # 相对项目目录：assets/xxx.mov 或 gen/shot_04.mp4
    in_point: float = Field(alias="in", ge=0)
    out_point: float = Field(alias="out", gt=0)
    speed: float = 1.0
    crop: Crop = "9:16-center"
    text: str = ""  # 这个镜头的字幕
    voiceover: str | None = None  # 这个镜头的口播稿
    segment_id: int | None = None  # asset_segments 的编号；AI 镜头没有
    matched_by: Literal["model", "rule"] | None = None
    reason: str = ""

    @property
    def duration(self) -> float:
        """这个镜头在成片里占多长。"""
        return (self.out_point - self.in_point) / self.speed


class Gap(BaseModel):
    shot: int = Field(ge=1)
    need: str
    fill: Literal["reshoot", "ai"]
    duration: float = Field(gt=0)
    prompt: str = ""  # fill 是 ai 时给生成模型的提示词


class PlanAudio(BaseModel):
    voiceover: str | None = None  # 相对项目目录：vo/take1.wav
    music: str | None = None  # 不配乐，音乐在 App 里发布时选


class EditPlan(BaseModel):
    project_id: str
    storyboard: str  # "v_0001@2"：参考视频编号 @ 分镜版本
    timeline: list[TimelineItem] = []
    gaps: list[Gap] = []
    audio: PlanAudio = PlanAudio()
    feedback: str = ""  # 这一版是带着什么意见规划的

    def dump_json(self) -> str:
        return self.model_dump_json(indent=2, by_alias=True)

    @property
    def duration(self) -> float:
        return sum(item.duration for item in self.timeline)

    @property
    def ai_shots(self) -> list[int]:
        return [item.shot for item in self.timeline if item.origin == ORIGIN_AI]

    @property
    def reshoot(self) -> list[Gap]:
        return [gap for gap in self.gaps if gap.fill == FILL_RESHOOT]


# ── 文案 ──


class CopyLine(BaseModel):
    shot: int = Field(description="分镜里的镜头序号")
    voiceover: str = Field(description="这个镜头的英文口播，按镜头时长控制字数（每秒约 2.5 个词）；这个镜头不说话就留空字符串")
    subtitle: str = Field(description="这个镜头烧在画面上的英文字幕，不超过 10 个词；不需要字幕就留空字符串")


class CopyDraft(BaseModel):
    """模型写的一套文案。"""

    lines: list[CopyLine] = Field(description="每个镜头一条，按镜头序号排")
    title: str = Field(description="发布时的英文标题（caption），一两句，不带话题标签")
    hashtags: list[str] = Field(description="3 到 6 个英文话题标签，不带 # 号")


class CopyDoc(BaseModel):
    """存成 copy.json 的文案，加上与参考视频台词的重合度。"""

    storyboard: str
    title: str = ""
    hashtags: list[str] = []
    lines: list[CopyLine] = []
    overlap: float = 0.0  # 新文案的短语有多大比例出现在参考文本里
    overlap_phrases: list[str] = []
    edited_by_user: bool = False

    def line_for(self, shot: int) -> CopyLine | None:
        return next((line for line in self.lines if line.shot == shot), None)

    @property
    def full_text(self) -> str:
        parts = [self.title, *[line.voiceover for line in self.lines], *[line.subtitle for line in self.lines]]
        return "\n".join(p for p in parts if p)
