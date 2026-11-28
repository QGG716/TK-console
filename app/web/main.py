"""操作台：FastAPI + Jinja2 + HTMX，服务端渲染，没有前端构建步骤。

启动：uv run python -m app.web
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

from app import jobs
from app.config import REQUIRED_SECRETS, AppConfig, load_config
from app.db import init_db, make_engine
from app.db.models import JOB_DONE, JOB_FAILED, JOB_QUEUED, JOB_RUNNING, Job, utcnow
from app.publish import service as publish_service
from app.publish import settings as publish_settings
from app.scout import schedule
from app.scout import store as scout_store
from app.web import favorites, publish, remake, storyboards

WEB_DIR = Path(__file__).resolve().parent

# 导航顺序
NAV = [
    ("/favorites", "收藏夹"),
    ("/storyboards", "分镜"),
    ("/remake", "翻拍工作台"),
    ("/publish", "发布队列"),
    ("/creators", "达人库"),
    ("/settings", "设置"),
]

# 还没做出来的页面：(路径, 名称, 页面上的一句说明, 在哪个里程碑做出来)
PAGES = [
    ("creators", "达人库", "看中的创作者在这里建档、选渠道、确认后发起建连。", "M5"),
]

JOB_STATUS_LABELS = {
    JOB_QUEUED: "排队中",
    JOB_RUNNING: "进行中",
    JOB_DONE: "已完成",
    JOB_FAILED: "失败",
}

ADAPTER_LABELS = {
    "llm": "模型",
    "sources": "候选视频数据",
    "tiktok": "TikTok 接口",
    "gen": "AI 辅助镜头",
    "mail": "邮件",
}


def _localtime(value: datetime | None) -> str:
    """库里存的是 UTC，页面上按这台电脑的本地时间显示。"""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().strftime("%m-%d %H:%M:%S")


def _compact(value: int | float | None) -> str:
    """大数字的简写：1234567 → 1.2M，85000 → 85K。没有数据显示“—”。"""
    if value is None:
        return "—"
    for limit, unit in ((1_000_000, "M"), (1_000, "K")):
        if abs(value) >= limit:
            return f"{value / limit:.1f}".rstrip("0").rstrip(".") + unit
    return str(int(value))


def create_app(config: AppConfig | None = None) -> FastAPI:
    config = config or load_config()
    config.ensure_dirs()
    engine = make_engine(config.db_path)
    init_db(engine)

    app = FastAPI(title="宠物带货视频流水线 · 操作台", docs_url=None, redoc_url=None)
    app.state.config = config
    app.state.engine = engine
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    # 只开放参考视频库（关键帧、代理文件）；数据库和其他数据目录不对外
    app.mount("/media/library", StaticFiles(directory=config.data_dir / "library"), name="library")
    # 以及翻拍项目的文件（素材关键帧、成片）
    app.mount("/media/projects", StaticFiles(directory=config.data_dir / "projects"), name="projects")

    templates = Jinja2Templates(directory=WEB_DIR / "templates")
    templates.env.filters["localtime"] = _localtime
    templates.env.filters["compact"] = _compact
    templates.env.globals.update(
        nav_pages=NAV,
        job_status_labels=JOB_STATUS_LABELS,
        # 样式和脚本的地址带上文件的修改时间：文件一改地址就变，浏览器不会继续用缓存里的旧版本
        static_version=int(max(path.stat().st_mtime for path in (WEB_DIR / "static").iterdir())),
    )

    app.state.templates = templates
    app.include_router(favorites.router)
    app.include_router(publish.router)
    app.include_router(storyboards.router)
    app.include_router(remake.router)

    def get_session() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    def jobs_context(session: Session) -> dict:
        recent = session.exec(select(Job).order_by(Job.id.desc()).limit(10)).all()
        return {"counts": jobs.status_counts(session), "recent_jobs": recent}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, session: Session = Depends(get_session)):
        persona = config.persona
        now = utcnow()
        today = schedule.due_date(now, persona)
        todays = [
            f
            for f in scout_store.list_favorites(session, persona)
            if f.day == today and not f.manual and not f.rejected
        ]
        scout = {"persona": persona, "count": len(todays), "top": todays[:3], "next_run": schedule.next_run(now, persona)}
        return templates.TemplateResponse(request, "home.html", {"active": "/", "scout": scout, **jobs_context(session)})

    @app.get("/partials/jobs", response_class=HTMLResponse)
    def jobs_partial(request: Request, session: Session = Depends(get_session)):
        return templates.TemplateResponse(request, "partials/jobs.html", jobs_context(session))

    @app.post("/jobs/echo", response_class=HTMLResponse)
    def enqueue_echo(request: Request, session: Session = Depends(get_session)):
        jobs.enqueue(session, "echo", {"message": "hello from 操作台"})
        return templates.TemplateResponse(request, "partials/jobs.html", jobs_context(session))

    def make_placeholder(slug: str, name: str, blurb: str, milestone: str):
        def page(request: Request):
            return templates.TemplateResponse(
                request,
                "placeholder.html",
                {"active": f"/{slug}", "title": name, "blurb": blurb, "milestone": milestone},
            )

        page.__name__ = f"page_{slug}"
        return page

    for slug, name, blurb, milestone in PAGES:
        app.get(f"/{slug}", response_class=HTMLResponse)(make_placeholder(slug, name, blurb, milestone))

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, error: str = "", notice: str = ""):
        settings = config.settings
        adapters = []
        for layer, impl in settings.adapters.model_dump().items():
            needed = REQUIRED_SECRETS.get((layer, impl), [])
            adapters.append({"label": ADAPTER_LABELS[layer], "layer": layer, "impl": impl, "needed": needed})
        # 只显示每个密钥填没填，不显示值
        secret_names = sorted({name for names in REQUIRED_SECRETS.values() for name in names})
        secrets_set = [(name, config.secrets.is_set(name)) for name in secret_names]
        return templates.TemplateResponse(
            request,
            "settings.html",
            {
                "active": "/settings",
                "settings": settings,
                "persona": config.persona,
                "adapters": adapters,
                "secrets_set": secrets_set,
                "qc_rules": config.qc_rules.rules,
                "publish": publish_settings.current(config),
                "accounts": publish.account_rows(config),
                "levels": list(publish_service.LEVELS),
                "level_names": publish_service.LEVEL_NAMES,
                "tiktok_is_fake": settings.adapters.tiktok == "fake",
                "error": error,
                "notice": notice,
            },
        )

    return app
