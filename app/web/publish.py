"""发布队列页、L2 的发布确认页，以及设置页里的发布设置、发布账号和 TikTok 授权。

任何往外发的动作都要使用者在这里逐条确认；确认之前 worker 不会碰它。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from sqlmodel import Session, select

from app.config import ConfigError, PublishAccount, PublishSettings, PublishWindow
from app.db.models import (
    PUBLISH_FAILED,
    PUBLISH_PENDING,
    PUBLISH_PUBLISHED,
    PUBLISH_PUSHED,
    PublishJob,
    utcnow,
)
from app.publish import service, settings, slots
from app.publish.outbox import caption_text
from app.storyboard.probe import VideoError, probe
from app.tiktok import PostOptions, TikTokError, get_tiktok, oauth
from app.tiktok.tokens import SCOPE_FAKE_SHOP, SCOPE_PUBLISH, SCOPE_UPLOAD, TokenSet, TokenStore

router = APIRouter()

STATUS_LABELS = {
    PUBLISH_PENDING: "待发布",
    PUBLISH_PUSHED: "已推送",
    PUBLISH_PUBLISHED: "已发布",
    PUBLISH_FAILED: "失败",
}
PRIVACY_NAMES = {
    "PUBLIC_TO_EVERYONE": "所有人可见",
    "MUTUAL_FOLLOW_FRIENDS": "互相关注的朋友可见",
    "FOLLOWER_OF_CREATOR": "粉丝可见",
    "SELF_ONLY": "仅自己可见",
}
PENDING_AUTH_TTL = 600  # 授权页开着超过这么多秒没回来，这次授权作废


def _url(anchor: str = "", **params) -> str:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v not in (None, ""))
    return "/publish" + (f"?{query}" if query else "") + (f"#{anchor}" if anchor else "")


def _settings_url(**params) -> str:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v not in (None, ""))
    return "/settings" + (f"?{query}" if query else "") + "#publish"


def _get_job(session: Session, job_id: int) -> PublishJob:
    job = session.get(PublishJob, job_id)
    if job is None:
        raise HTTPException(404, "没有这条发布任务")
    return job


def _la(moment: datetime | None) -> str:
    return moment.astimezone(slots.TZ).strftime("%m-%d %H:%M") if moment else ""


def _act(request: Request, job_id: int, action, anchor: str | None = None) -> RedirectResponse:
    """对一条任务做一个操作；做不了就把原因带回页面。"""
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        job = _get_job(session, job_id)
        try:
            action(session, config, job, utcnow())
        except service.PublishError as exc:
            return RedirectResponse(_url(f"j{job_id}", error=str(exc)), status_code=303)
    return RedirectResponse(_url(anchor or f"j{job_id}"), status_code=303)


# ── 发布队列 ──


@router.get("/publish", response_class=HTMLResponse)
def publish_page(request: Request, error: str = "", notice: str = ""):
    config = request.app.state.config
    now = utcnow()
    with Session(request.app.state.engine) as session:
        service.prepare_all(session, config, now)
        rows = []
        for job in session.exec(select(PublishJob).order_by(PublishJob.id.desc())).all():
            details = job.details or {}
            group = job.status
            if job.status == PUBLISH_PENDING:
                group = "confirmed" if job.confirmed_at else "todo"
            rows.append(
                {
                    "job": job,
                    "d": details,
                    "group": group,
                    "caption": caption_text(details.get("title", ""), details.get("hashtags", [])),
                    "when_la": _la(job.scheduled_at),
                    "pushed_la": _la(datetime.fromisoformat(details["pushed_at"])) if details.get("pushed_at") else "",
                    "due": bool(job.scheduled_at and job.scheduled_at <= now),
                    "level": service.level_for(config, job.account) if not job.confirmed_at else job.level,
                    "max_level": service.max_level(config, job.account),
                }
            )
        publish = settings.current(config)
        groups = {key: [r for r in rows if r["group"] == key] for key in ("todo", "confirmed", "pushed", "failed")}
        groups["todo"].sort(key=lambda r: (r["job"].scheduled_at or now, r["job"].id))
        groups["confirmed"].sort(key=lambda r: (r["job"].scheduled_at or now, r["job"].id))
        published = [r for r in rows if r["group"] == PUBLISH_PUBLISHED][:20]
        return request.app.state.templates.TemplateResponse(
            request,
            "publish.html",
            {
                "active": "/publish",
                "groups": groups,
                "published": published,
                "total": len(rows),
                "publish": publish,
                "accounts": [a.name for a in publish.accounts],
                "level_names": service.LEVEL_NAMES,
                "tiktok_is_fake": config.settings.adapters.tiktok == "fake",
                "busy": bool(groups["confirmed"]) or any(r["job"].level != "L0" and r["d"].get("next_poll_at") for r in groups["pushed"]),
                "error": error,
                "notice": notice,
            },
        )


@router.post("/publish/{job_id}/account")
def publish_account(request: Request, job_id: int, account: str = Form("")):
    return _act(request, job_id, lambda s, c, job, now: service.assign_account(s, c, job, account, now))


@router.post("/publish/{job_id}/confirm")
def publish_confirm(request: Request, job_id: int, send_now: str = Form(""), product_id: str = Form("")):
    """确认这一条可以发。公开直发（L2）要先去确认页上选可见范围等，不能在这里一键确认。"""
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        job = _get_job(session, job_id)
        if job.status == PUBLISH_PENDING and not job.confirmed_at and service.level_for(config, job.account) == "L2":
            return RedirectResponse(f"/publish/{job_id}/confirm", status_code=303)
    return _act(
        request,
        job_id,
        lambda s, c, job, now: service.confirm(s, c, job, now, product_id=product_id, send_now=bool(send_now)),
    )


@router.post("/publish/{job_id}/unconfirm")
def publish_unconfirm(request: Request, job_id: int):
    return _act(request, job_id, lambda s, c, job, now: service.unconfirm(s, job, now))


@router.post("/publish/{job_id}/done")
def publish_done(request: Request, job_id: int):
    return _act(request, job_id, lambda s, c, job, now: service.mark_published(s, job, now))


@router.post("/publish/{job_id}/retry")
def publish_retry(request: Request, job_id: int):
    return _act(request, job_id, lambda s, c, job, now: service.retry(s, c, job, now))


# ── L2：发布确认页（按官方的 Content Sharing Guidelines）──


def _l2_context(request: Request, session: Session, job: PublishJob, **extra) -> dict:
    config = request.app.state.config
    details = job.details or {}
    info, problem = None, ""
    try:
        info = get_tiktok(config).get_creator_info(job.account)
    except TikTokError as exc:
        problem = str(exc)  # 查不到账号信息（比如今天不能再发了）：不能继续这次发布
    duration = None
    try:
        duration = probe(config.data_dir / details.get("video", "")).duration
    except VideoError:
        pass
    too_long = bool(info and info.max_video_post_duration_sec and duration and duration > info.max_video_post_duration_sec)
    return {
        "active": "/publish",
        "job": job,
        "d": details,
        "info": info,
        "problem": problem,
        "too_long": too_long,
        "duration": duration,
        "privacy_names": PRIVACY_NAMES,
        "when_la": _la(job.scheduled_at),
        "form": {},
        "tiktok_is_fake": config.settings.adapters.tiktok == "fake",
        **extra,
    }


@router.get("/publish/{job_id}/confirm", response_class=HTMLResponse)
def publish_confirm_page(request: Request, job_id: int):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        job = _get_job(session, job_id)
        if job.status != PUBLISH_PENDING or job.confirmed_at or service.level_for(config, job.account) != "L2":
            return RedirectResponse(_url(f"j{job_id}"), status_code=303)
        return request.app.state.templates.TemplateResponse(
            request, "publish_confirm.html", _l2_context(request, session, job)
        )


@router.post("/publish/{job_id}/confirm-post")
async def publish_confirm_post(request: Request, job_id: int):
    config = request.app.state.config
    form = await request.form()
    checked = lambda name: form.get(name) is not None  # noqa: E731
    with Session(request.app.state.engine) as session:
        job = _get_job(session, job_id)
        context = _l2_context(request, session, job, form=dict(form))
        info = context["info"]

        problems = []
        if info is None:
            problems.append(context["problem"] or "查不到账号信息，现在不能发布")
        elif context["too_long"]:
            problems.append(f"这条成片比这个账号允许的最长时长（{info.max_video_post_duration_sec} 秒）还长")
        privacy = str(form.get("privacy_level", ""))
        if info and privacy not in info.privacy_level_options:
            problems.append("请选择谁可以看这条视频")
        commercial = checked("commercial")
        brand_organic = commercial and checked("brand_organic")
        brand_content = commercial and checked("brand_content")
        if commercial and not (brand_organic or brand_content):
            problems.append("打开了商业内容披露，就要说明是推广你自己的生意、第三方，还是两者都有")
        if brand_content and privacy == "SELF_ONLY":
            problems.append("给第三方做的推广（Branded content）不能设成仅自己可见")
        if not checked("consent"):
            problems.append("发布前要勾选同意声明")
        if problems:
            context["errors"] = problems
            return request.app.state.templates.TemplateResponse(
                request, "publish_confirm.html", context, status_code=400
            )

        options = PostOptions(
            privacy_level=privacy,
            allow_comment=checked("allow_comment") and not info.comment_disabled,
            allow_duet=checked("allow_duet") and not info.duet_disabled,
            allow_stitch=checked("allow_stitch") and not info.stitch_disabled,
            brand_organic=brand_organic,
            brand_content=brand_content,
            # 成片里有 AI 镜头时一定打标注，不让取消
            is_aigc=bool((job.details or {}).get("is_aigc")) or checked("is_aigc"),
        )
        try:
            service.confirm(
                session, config, job, utcnow(), options=options, title=str(form.get("title", "")), send_now=checked("send_now")
            )
        except service.PublishError as exc:
            context["errors"] = [str(exc)]
            return request.app.state.templates.TemplateResponse(
                request, "publish_confirm.html", context, status_code=400
            )
    notice = "已确认。发布后平台还要处理几分钟，才会出现在账号主页上。"
    return RedirectResponse(_url(f"j{job_id}", notice=notice), status_code=303)


# ── 设置页：发布设置与账号 ──


def account_rows(config) -> list[dict]:
    """设置页上每个账号一行：定的级别、现在能用的最高级别、连接状态。"""
    store = TokenStore(config.data_dir)
    fake_adapter = config.settings.adapters.tiktok == "fake"
    rows = []
    for account in settings.current(config).accounts:
        tokens = store.get(account.name)
        usable = tokens is not None and tokens.fake == fake_adapter and not tokens.refresh_expired()
        rows.append(
            {
                "name": account.name,
                "level": account.level,
                "max_level": service.max_level(config, account.name),
                "effective": service.level_for(config, account.name),
                "connected": usable,
                "stale": tokens is not None and not usable,
                "scopes": sorted(tokens.scopes) if tokens else [],
                "valid_until": tokens.refresh_expires_at.astimezone().strftime("%Y-%m-%d") if usable else "",
            }
        )
    return rows


def _save(request: Request, publish: PublishSettings, notice: str) -> RedirectResponse:
    try:
        settings.save(request.app.state.config, publish)
    except ConfigError as exc:
        return RedirectResponse(_settings_url(error=str(exc)), status_code=303)
    return RedirectResponse(_settings_url(notice=notice), status_code=303)


@router.post("/settings/publish")
async def settings_publish(request: Request):
    """保存每日上限、发布时段和各账号的级别。"""
    config = request.app.state.config
    form = await request.form()
    current = settings.current(config)
    accounts = []
    for account in current.accounts:
        level = str(form.get(f"level.{account.name}", account.level))
        ceiling = service.max_level(config, account.name)
        if level in service.LEVELS and service.LEVELS.index(level) > service.LEVELS.index(ceiling):
            return RedirectResponse(
                _settings_url(error=f"账号 {account.name} 现在最高只能用到 {ceiling}：{level} 需要先连接 TikTok 并拿到对应的权限。"),
                status_code=303,
            )
        accounts.append({"name": account.name, "level": level})
    try:
        publish = PublishSettings(
            daily_limit=int(str(form.get("daily_limit", current.daily_limit))),
            window=PublishWindow(start=str(form.get("start", "")), end=str(form.get("end", ""))),
            accounts=[PublishAccount(**a) for a in accounts],
        )
    except (ValidationError, ValueError):
        return RedirectResponse(
            _settings_url(error="没有保存：每日上限要是不小于 0 的整数，时间要写成 HH:MM，级别只能是 L0 到 L3。"),
            status_code=303,
        )
    return _save(request, publish, "发布设置已保存。")


@router.post("/settings/accounts/add")
def settings_account_add(request: Request, name: str = Form("")):
    current = settings.current(request.app.state.config)
    try:
        account = PublishAccount(name=name.strip(), level="L0")
    except ValidationError:
        return RedirectResponse(_settings_url(error="账号名不能为空。"), status_code=303)
    publish = current.model_copy(update={"accounts": [*current.accounts, account]})
    return _save(request, publish, f"已添加账号 {account.name}（手动发布）。要用草稿箱或直发，先连接 TikTok。")


@router.post("/settings/accounts/remove")
def settings_account_remove(request: Request, name: str = Form("")):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        waiting = [
            job.id
            for job in session.exec(select(PublishJob).where(PublishJob.status.in_((PUBLISH_PENDING, PUBLISH_PUSHED))))
            if job.account == name
        ]
    if waiting:
        return RedirectResponse(
            _settings_url(error=f"账号 {name} 还有 {len(waiting)} 条没发完的任务，先在发布队列里处理掉。"), status_code=303
        )
    current = settings.current(config)
    publish = current.model_copy(update={"accounts": [a for a in current.accounts if a.name != name]})
    TokenStore(config.data_dir).delete(name)
    return _save(request, publish, f"已删除账号 {name}，它的授权也一并清掉了。")


# ── TikTok 授权 ──


def _redirect_uri(request: Request) -> str:
    """授权回调地址：就是操作台自己的地址。TikTok 的桌面应用授权只允许 localhost 或 127.0.0.1。"""
    host = request.headers.get("host", "")
    if urlsplit(f"//{host}").hostname not in oauth.LOOPBACK_HOSTS:
        raise HTTPException(400, "连接 TikTok 账号要从这台电脑上用 http://127.0.0.1 或 http://localhost 打开操作台")
    return f"http://{host}{oauth.CALLBACK_PATH}"


def _pending(request: Request) -> dict:
    if not hasattr(request.app.state, "oauth_pending"):
        request.app.state.oauth_pending = {}
    pending = request.app.state.oauth_pending
    for state in [s for s, item in pending.items() if time.time() - item["at"] > PENDING_AUTH_TTL]:
        pending.pop(state, None)
    return pending


@router.post("/publish/tiktok/connect")
def tiktok_connect(request: Request, account: str = Form(""), direct: str = Form(""), shop: str = Form("")):
    """连接一个 TikTok 账号。真客户端：跳去 TikTok 的授权页；假客户端：在本地记一个假授权。"""
    config = request.app.state.config
    if account not in service.account_levels(config):
        return RedirectResponse(_settings_url(error=f"设置里没有账号 {account}。"), status_code=303)
    scopes = ["user.info.basic", SCOPE_UPLOAD] + ([SCOPE_PUBLISH] if direct else [])

    if config.settings.adapters.tiktok == "fake":
        now = datetime.now(timezone.utc)
        if shop:
            scopes.append(SCOPE_FAKE_SHOP)
        TokenStore(config.data_dir).put(
            account,
            TokenSet(
                access_token="fake", refresh_token="fake", open_id=f"fake-{account}", scope=",".join(scopes), fake=True,
                expires_at=now + timedelta(hours=2), refresh_expires_at=now + timedelta(days=180),
            ),  # fmt: skip
        )
        return RedirectResponse(
            _settings_url(notice=f"已给 {account} 记了一个假授权（现在是假的 TikTok 客户端，什么都不会真的发出去）。"),
            status_code=303,
        )

    redirect_uri = _redirect_uri(request)
    state = oauth.make_state()
    verifier, challenge = oauth.make_pkce()
    _pending(request)[state] = {"account": account, "verifier": verifier, "redirect_uri": redirect_uri, "at": time.time()}
    url = oauth.authorize_url(
        client_key=config.secrets.tiktok_client_key.get_secret_value(),
        redirect_uri=redirect_uri,
        scopes=scopes,
        state=state,
        code_challenge=challenge,
    )
    return RedirectResponse(url, status_code=303)


@router.get(oauth.CALLBACK_PATH)
def tiktok_callback(
    request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""
):
    """TikTok 授权页跳回来的地方：核对 state，用授权码换令牌并存下来。"""
    config = request.app.state.config
    pending = _pending(request).pop(state, None)
    if pending is None:
        return RedirectResponse(_settings_url(error="这次授权对不上或已经过期，请重新点“连接”。"), status_code=303)
    if error or not code:
        reason = error_description or error or "没有拿到授权码"
        return RedirectResponse(_settings_url(error=f"没有连接成功：{reason}"), status_code=303)
    try:
        with httpx.Client(timeout=30.0) as http:
            tokens = oauth.exchange_code(
                http,
                client_key=config.secrets.tiktok_client_key.get_secret_value(),
                client_secret=config.secrets.tiktok_client_secret.get_secret_value(),
                code=code,
                redirect_uri=pending["redirect_uri"],
                code_verifier=pending["verifier"],
            )
    except TikTokError as exc:
        return RedirectResponse(_settings_url(error=str(exc)), status_code=303)
    TokenStore(config.data_dir).put(pending["account"], tokens)
    got = "、".join(sorted(tokens.scopes)) or "（平台没有返回权限列表）"
    return RedirectResponse(_settings_url(notice=f"{pending['account']} 已连接。拿到的权限：{got}"), status_code=303)


@router.post("/publish/tiktok/disconnect")
def tiktok_disconnect(request: Request, account: str = Form("")):
    """断开：删掉本机存的令牌。（不调平台的撤销接口；要彻底撤销请在 TikTok App 的授权管理里移除。）"""
    TokenStore(request.app.state.config.data_dir).delete(account)
    return RedirectResponse(_settings_url(notice=f"已断开 {account}，本机存的授权删掉了。"), status_code=303)
