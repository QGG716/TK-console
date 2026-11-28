"""SPEC 第 6 节的 11 张表。

约定：
- 时间一律用带时区的 UTC（utcnow()）；库里存 UTC，读出来也是带时区的 UTC，
  显示或按洛杉矶时间计算时再换算。不带时区的时间写库会直接报错。
- 结构不固定的内容（分数明细、标签、任务参数等）用 JSON 列。
- 状态字段存字符串，取值见各表上方的常量。
"""

from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# videos.label
LABEL_VIRAL = "viral"  # 爆款
LABEL_COMMERCE = "commerce"  # 带货

# jobs.status
JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_FAILED = "failed"
JOB_STATUSES = (JOB_QUEUED, JOB_RUNNING, JOB_DONE, JOB_FAILED)

# publish_jobs.status：待发布 → 已推送 → 已发布 / 失败
PUBLISH_PENDING = "pending"
PUBLISH_PUSHED = "pushed"
PUBLISH_PUBLISHED = "published"
PUBLISH_FAILED = "failed"

# projects.status：新建 → 待审（出了片）/ 先补拍（缺口或 AI 镜头超限，没出片）→ 已通过 / 已打回
PROJECT_DRAFT = "draft"
PROJECT_NEEDS_RESHOOT = "needs_reshoot"
PROJECT_REVIEW = "review"
PROJECT_APPROVED = "approved"
PROJECT_REJECTED = "rejected"

# creators.status：待联系 → 已邀约 → 已回复 → 已寄样 → 已出片 → 长期合作；任何一步可标为不合适
CREATOR_STATUSES = ("to_contact", "invited", "replied", "sampled", "posted", "partner", "unfit")


class Video(SQLModel, table=True):
    __tablename__ = "videos"

    id: int | None = Field(default=None, primary_key=True)
    url: str | None = Field(default=None, index=True, unique=True)  # 手动拖文件收藏时可以没有链接
    author_handle: str | None = Field(default=None, index=True)
    caption: str | None = None
    duration: float | None = None
    posted_at: datetime | None = None
    label: str | None = Field(default=None, index=True)  # viral / commerce
    hot: bool = False  # 带货且同时达到爆款线，加“爆”标记
    cover_url: str | None = None
    local_path: str | None = None  # 参考视频子目录，相对 data/
    created_at: datetime = Field(default_factory=utcnow, index=True)


class VideoMetrics(SQLModel, table=True):
    __tablename__ = "video_metrics"

    id: int | None = Field(default=None, primary_key=True)
    video_id: int = Field(foreign_key="videos.id", index=True)
    captured_at: datetime = Field(default_factory=utcnow)
    plays: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    linked_product: str | None = None
    units_sold: int | None = None


class ScoutReview(SQLModel, table=True):
    __tablename__ = "scout_reviews"

    id: int | None = Field(default=None, primary_key=True)
    video_id: int = Field(foreign_key="videos.id", index=True)
    score: int
    breakdown: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))  # 五项各 0–20
    reason: str = ""  # mmu 的一句中文收藏理由
    user_override: str | None = None  # 我改过的分类；下次打分时作为样例
    created_at: datetime = Field(default_factory=utcnow, index=True)


class Storyboard(SQLModel, table=True):
    __tablename__ = "storyboards"

    id: int | None = Field(default=None, primary_key=True)
    video_id: int = Field(foreign_key="videos.id", index=True)
    version: int = 1
    json_path: str
    edited_by_user: bool = False
    created_at: datetime = Field(default_factory=utcnow)


class Project(SQLModel, table=True):
    __tablename__ = "projects"

    id: int | None = Field(default=None, primary_key=True)
    storyboard_id: int = Field(foreign_key="storyboards.id", index=True)
    product_name: str
    selling_points: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    status: str = PROJECT_DRAFT
    created_at: datetime = Field(default_factory=utcnow)


class AssetSegment(SQLModel, table=True):
    __tablename__ = "asset_segments"

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    path: str
    start: float
    end: float
    tags: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class Render(SQLModel, table=True):
    __tablename__ = "renders"

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    version: int = 1
    path: str
    qc_report: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    approved: bool | None = None  # None 待审，True 通过，False 打回
    feedback: str | None = None  # 打回时写的意见，重新规划时带上
    created_at: datetime = Field(default_factory=utcnow)


class PublishJob(SQLModel, table=True):
    __tablename__ = "publish_jobs"

    id: int | None = Field(default=None, primary_key=True)
    render_id: int = Field(foreign_key="renders.id", index=True)
    account: str | None = None
    level: str  # L0 / L1 / L2 / L3
    scheduled_at: datetime | None = Field(default=None, index=True)
    status: str = Field(default=PUBLISH_PENDING, index=True)
    remote_id: str | None = None
    error: str | None = None
    confirmed_at: datetime | None = None  # 我在操作台确认这一条可以发的时刻；没确认的不会往外发
    # 标题、话题标签、商品、是否含 AI 镜头、尝试次数、平台状态等，结构见 app/publish/service.py
    details: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Creator(SQLModel, table=True):
    __tablename__ = "creators"

    id: int | None = Field(default=None, primary_key=True)
    handle: str = Field(index=True, unique=True)
    profile_url: str | None = None
    followers: int | None = None
    avg_plays: int | None = None  # 近 30 天平均播放
    tags: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    is_affiliate: bool | None = None  # 联盟接口获批前留空
    email: str | None = None  # 主页公开的商务邮箱
    source_video_id: int | None = Field(default=None, foreign_key="videos.id")
    notes: str = ""
    status: str = Field(default="to_contact", index=True)
    next_follow_up: date | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utcnow)


class Outreach(SQLModel, table=True):
    __tablename__ = "outreach"

    id: int | None = Field(default=None, primary_key=True)
    creator_id: int = Field(foreign_key="creators.id", index=True)
    channel: str  # affiliate / email / manual_dm
    body: str
    sent_at: datetime | None = None  # 我确认发送之后才有值
    reply_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class Job(SQLModel, table=True):
    __tablename__ = "jobs"

    id: int | None = Field(default=None, primary_key=True)
    type: str = Field(index=True)
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    status: str = Field(default=JOB_QUEUED, index=True)
    attempts: int = 0
    error: str | None = None
    progress: float = 0.0  # 0–1
    result: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


TABLE_NAMES = (
    "videos",
    "video_metrics",
    "scout_reviews",
    "storyboards",
    "projects",
    "asset_segments",
    "renders",
    "publish_jobs",
    "creators",
    "outreach",
    "jobs",
)
