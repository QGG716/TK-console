"""分镜的数据结构：storyboard.json（SPEC 第 7 节）以及让模型填写的两个结构。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

ShotSize = Literal["特写", "中景", "全景"]
Role = Literal["hook", "problem", "demo", "proof", "cta"]

SHOT_SIZES: tuple[str, ...] = ("特写", "中景", "全景")
ROLES: tuple[str, ...] = ("hook", "problem", "demo", "proof", "cta")

_TIME_TOLERANCE = 0.05  # 秒


class ShotDescription(BaseModel):
    """模型看一个镜头的首、中、尾三帧后填写的字段。"""

    shot_size: ShotSize = Field(description="景别")
    camera: str = Field(description="运镜，例如：固定、手持跟拍、推近、拉远、摇、俯拍")
    subject_action: str = Field(description="主体与动作：谁（人、宠物、产品）在做什么，一句中文")
    on_screen_text: str = Field(description="画面上的文字，照原文抄写，不翻译；没有就留空字符串")
    audio: str = Field(description="音乐与音效，例如：原声、轻快配乐、音效；只能从画面和台词推断时写“未知”")
    role: Role = Field(description="这个镜头在整条视频结构里的作用")
    product_visible: bool = Field(description="要卖的产品是否出现在画面里")
    remake_note: str = Field(description="翻拍要点：换成自己的人、宠物、产品时，这个镜头要拍到什么，一句中文")


class StructureAnalysis(BaseModel):
    """模型通读全部镜头后给出的整体结构。"""

    hook_type: str = Field(description="开头钩子的类型，几个字，例如：反差开场、痛点提问、结果前置")
    segments: list[Role] = Field(description="按时间顺序的段落划分，相邻相同的作用合并成一段")
    pacing: str = Field(description="节奏：镜头快慢的变化，一句中文")
    summary: str = Field(description="结构摘要：这条视频是怎么一步步把人留住并引向产品的，两三句中文")


class Shot(BaseModel):
    index: int = Field(ge=1)
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    duration: float = Field(gt=0)
    shot_size: ShotSize
    camera: str = ""
    subject_action: str = ""
    on_screen_text: str = ""
    speech: str = ""
    audio: str = ""
    role: Role
    product_visible: bool = False
    remake_note: str = ""
    frames: list[str] = []  # 首、中、尾三帧的文件名，在同目录的 frames/ 下


class Structure(BaseModel):
    hook_type: str = ""
    segments: list[Role] = []
    pacing: str = ""
    summary: str = ""


class StoryboardDoc(BaseModel):
    video_id: str
    duration: float = Field(gt=0)
    shot_count: int = Field(ge=1)
    structure: Structure
    shots: list[Shot]

    @model_validator(mode="after")
    def _consistent(self) -> StoryboardDoc:
        if self.shot_count != len(self.shots):
            raise ValueError(f"shot_count 是 {self.shot_count}，但有 {len(self.shots)} 个镜头")
        previous_end = 0.0
        for position, shot in enumerate(self.shots, start=1):
            if shot.index != position:
                raise ValueError(f"第 {position} 个镜头的 index 是 {shot.index}")
            if shot.end <= shot.start:
                raise ValueError(f"镜头 {shot.index} 的结束时间不晚于开始时间")
            if abs(shot.duration - (shot.end - shot.start)) > _TIME_TOLERANCE:
                raise ValueError(f"镜头 {shot.index} 的 duration 与起止时间对不上")
            if abs(shot.start - previous_end) > _TIME_TOLERANCE:
                raise ValueError(f"镜头 {shot.index} 没有接在上一个镜头后面")
            previous_end = shot.end
        if abs(previous_end - self.duration) > max(_TIME_TOLERANCE, 0.02 * self.duration):
            raise ValueError("镜头没有铺满整条视频")
        return self

    @property
    def average_shot_duration(self) -> float:
        return self.duration / self.shot_count
