"""`clipper` command-line entrypoint."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import signal
import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn

import typer
from pydantic import SecretStr, ValidationError

from clipper import jobs
from clipper.config import (
    CREATOR_NAME_PATTERN,
    DEFAULT_CONFIG_PATH,
    AppConfig,
    ConfigError,
    MissingSecretError,
    Secrets,
    load_config,
)
from clipper.db import DEFAULT_DB_PATH, MigrationError, connect, current_version, migrate
from clipper.export import DEFAULT_OUTPUT_DIR
from clipper.monitor import CycleReport, FirstRun, YouTubeMonitor
from clipper.pipeline import build_commentary_stages, build_stages
from clipper.posting.cli import app as posts_app
from clipper.posting.stage import HEARTBEAT_BUSY_MS, PostingStage
from clipper.submissions_cli import app as campaigns_app
from clipper.urls import InvalidSourceURL, parse_source_url

if TYPE_CHECKING:
    import httpx

    from clipper.accounts import Account, AccountsConfig
    from clipper.campaigns import PostingConfig
    from clipper.commentary.config import CommentaryConfig
    from clipper.commentary.daily import DailyTarget
    from clipper.insights.collect import InsightsAccount, InsightsCollector
    from clipper.notify import Notify
    from clipper.posting.models import Publisher
    from clipper.resolve import CommentaryResolved, Resolved
    from clipper.sources.youtube import MetadataProvider, YouTubeSource

EXIT_NOT_IMPLEMENTED = 70  # EX_SOFTWARE; distinct from Click's usage-error code 2
MANUAL_CREATOR = "manual"
logger = logging.getLogger(__name__)

app = typer.Typer(
    help="24/7 auto-clipper: detect, transcribe, select highlights, render, review.",
    no_args_is_help=True,
    add_completion=False,
    # Older typer printed local variables (environment, secrets) in tracebacks by default.
    pretty_exceptions_show_locals=False,
)
app.add_typer(posts_app, name="posts")
app.add_typer(campaigns_app, name="campaigns")
insights_app = typer.Typer(
    help="Channel insights (CLP-154): collect now, print the weekly summary, tag a Short.",
    no_args_is_help=True,
)
app.add_typer(insights_app, name="insights")


@dataclass(frozen=True)
class AppContext:
    config_path: Path
    db_path: Path


def _app(ctx: typer.Context) -> AppContext:
    assert isinstance(ctx.obj, AppContext)
    return ctx.obj


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(code=code)


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path, typer.Option(envvar="CLIPPER_CONFIG", help="Path to creators.yaml.")
    ] = DEFAULT_CONFIG_PATH,
    db: Annotated[Path, typer.Option(envvar="CLIPPER_DB", help="Path to SQLite DB.")] = (
        DEFAULT_DB_PATH
    ),
) -> None:
    ctx.obj = AppContext(config_path=config, db_path=db)


def _not_implemented(issue: str) -> NoReturn:
    _fail(f"not implemented yet ({issue})", code=EXIT_NOT_IMPLEMENTED)


def _setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request URL at INFO; URLs may carry credentials (signed media URLs,
    # query-string keys), so only its warnings are kept.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


@app.command("check-config")
def check_config(ctx: typer.Context) -> None:
    """Validate creators.yaml and print a summary."""
    try:
        cfg = load_config(_app(ctx).config_path)
    except ConfigError as exc:
        _fail(str(exc))
    typer.echo(f"ok: {len(cfg.creators)} creators")
    for creator in cfg.creators:
        platforms = [p for p in ("youtube", "twitch") if getattr(creator, p) is not None]
        typer.echo(f"  - {creator.name} [{creator.region}] {', '.join(platforms)}")
    accounts = _check_accounts(_app(ctx).config_path, cfg)
    _check_campaigns(_app(ctx).config_path, cfg, accounts)
    _check_commentary(_app(ctx).config_path, accounts)


def _check_campaigns(config_path: Path, cfg: AppConfig, accounts: AccountsConfig) -> None:
    """Campaigns summary for check-config (CLP-97), with the audience policy guard."""
    from clipper.campaigns import (
        campaigns_path,
        load_campaigns,
        summary,
        unconfigured_campaigns,
    )

    path = campaigns_path(config_path)
    try:
        campaigns = load_campaigns(path, cfg, accounts)
    except ConfigError as exc:
        _fail(str(exc))
    found = "" if path.exists() else f" ({path} not found)"
    typer.echo(f"ok: {len(campaigns.campaigns)} campaigns{found}")
    for campaign in campaigns.campaigns:
        typer.echo(f"  - {summary(campaign)}")
    for warning in unconfigured_campaigns(accounts, campaigns):
        typer.echo(f"warning: {warning}", err=True)


def _check_commentary(config_path: Path, accounts: AccountsConfig) -> None:
    """Commentary channels summary for check-config (CLP-143)."""
    from clipper.commentary.config import (
        commentary_path,
        default_brand_dir,
        load_commentary,
        missing_icons,
        summary,
        unchanneled_accounts,
        youtube_pins_note,
    )

    path = commentary_path(config_path)
    try:
        commentary = load_commentary(path, accounts)
    except ConfigError as exc:
        _fail(str(exc))
    found = "" if path.exists() else f" ({path} not found)"
    typer.echo(f"ok: {len(commentary.channels)} commentary channels{found}")
    by_id = {a.id: a for a in accounts.accounts}
    for channel in commentary.channels:
        settings = commentary.settings_for(channel)
        typer.echo(f"  - {summary(channel, settings, by_id[channel.account])}")
        if (note := youtube_pins_note(channel)) is not None:
            typer.echo(f"note: {note}")
    for warning in unchanneled_accounts(accounts, commentary):
        typer.echo(f"warning: {warning}", err=True)
    for warning in missing_icons(commentary, default_brand_dir()):
        typer.echo(f"warning: {warning}", err=True)


def _check_accounts(config_path: Path, cfg: AppConfig) -> AccountsConfig:
    """Accounts summary for check-config (CLP-91): token status only, never values."""
    from clipper.accounts import (
        account_tokens,
        accounts_path,
        load_accounts,
        token_environment,
        token_status,
    )

    path = accounts_path(config_path)
    try:
        accounts = load_accounts(path, cfg)
    except ConfigError as exc:
        _fail(str(exc))
    found = "" if path.exists() else f" ({path} not found; posting is off)"
    env = token_environment()
    typer.echo(f"ok: {len(accounts.accounts)} accounts{found}")
    for a in accounts.accounts:
        state = "" if a.enabled else " (disabled)"
        typer.echo(
            f"  - {a.id}{state} {a.platform} {a.handle} [{a.market}] {a.posts_per_day}/day "
            f"windows {', '.join(a.windows)} {a.timezone}; "
            f"tokens: {token_status(account_tokens(a.id, env))}"
            + (f"; campaign {a.campaign}" if a.campaign else "")
            + (f"; content {a.content}" if a.content != "clips" else "")
            + (f"; channel {a.channel_id}" if a.channel_id else "")
        )
    return accounts


@app.command("doctor")
def doctor_cmd() -> None:
    """Check ffmpeg, ffprobe, yt-dlp, its challenge solver (Deno), node and Kokoro (TTS).

    Needs no config file or database. Exits 1 when any check failed."""
    from clipper import doctor

    checks = doctor.run_checks()
    for check in checks:
        typer.echo(doctor.format_check(check))
    typer.echo(doctor.summary(checks))
    if any(c.status == "fail" for c in checks):
        raise typer.Exit(code=1)


@app.command("migrate")
def migrate_cmd(ctx: typer.Context) -> None:
    """Create or upgrade the SQLite schema."""
    db_path = _app(ctx).db_path
    try:
        conn = connect(db_path)
        try:
            applied = migrate(conn)
            version = current_version(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError, MigrationError) as exc:
        _fail(f"migrate failed for {db_path}: {exc}")
    if applied:
        typer.echo(f"applied migrations: {', '.join(map(str, applied))}")
    else:
        typer.echo(f"schema up to date (version {version})")


def _youtube_source(secrets: Secrets, http: httpx.Client, cancel: threading.Event) -> YouTubeSource:
    """RSS gate plus `_youtube_provider`'s metadata; `cancel` kills a running yt-dlp child.
    A seam for tests."""
    from clipper.sources.youtube import YouTubeSource

    return YouTubeSource(http, _youtube_provider(secrets, http, cancel))


def _print_cycle(report: CycleReport) -> None:
    from clipper.pipeline.common import strip_control

    for poll in report.polls:
        first = " (first poll)" if poll.first_run else ""
        typer.echo(f"{poll.creator}: {poll.new} new{first}")
        for job_id, video_id, title in poll.enqueued:
            typer.echo(f"  enqueued job {job_id}: {video_id} {strip_control(title or '')}")
    for job_id, item_id in report.commentary:
        typer.echo(f"commentary: enqueued job {job_id}: {item_id}")
    for name in report.unresolved:
        typer.echo(f"{name}: no channel_id; run `clipper resolve`")
    for error in report.errors:
        item = f" {error['item']}" if "item" in error else ""
        typer.echo(f"{error['creator']}{item}: error: {error['error']}", err=True)
    typer.echo(
        f"cycle done: {report.items_new} job(s) enqueued, {report.quota_units} quota unit(s),"
        f" {len(report.errors)} error(s)"
    )


def _commentary_targets(config_path: Path, cfg: AppConfig) -> list[DailyTarget]:
    """The commentary channels the monitor makes a daily job for (CLP-143). Read once at
    start: restart the monitor after editing accounts.yaml or commentary.yaml. Raises
    ConfigError for an invalid file."""
    from clipper.accounts import accounts_path, load_accounts
    from clipper.commentary.config import commentary_path, load_commentary
    from clipper.commentary.daily import daily_targets

    accounts = load_accounts(accounts_path(config_path), cfg)
    return daily_targets(load_commentary(commentary_path(config_path), accounts), accounts)


def _after_cycle(*hooks: Callable[[], object] | None) -> Callable[[], None]:
    """One monitor hook that runs the given hooks in order (the janitor, then insights).
    A hook that raises is logged (redacted) and the next one still runs, so neither can
    stop the monitor."""
    from clipper.redact import redact

    live = [hook for hook in hooks if hook is not None]

    def run() -> None:
        for hook in live:
            try:
                hook()
            except Exception as exc:
                logger.error(
                    "run-monitor: an after-cycle hook failed: %s",
                    redact(f"{type(exc).__name__}: {exc}"),
                )

    return run


def _insights_accounts(config_path: Path, cfg: AppConfig) -> list[InsightsAccount]:
    """The enabled YouTube commentary accounts of accounts.yaml (CLP-154). Raises
    ConfigError for an invalid file."""
    from clipper.accounts import accounts_path, load_accounts
    from clipper.insights.collect import insights_accounts

    return insights_accounts(load_accounts(accounts_path(config_path), cfg).accounts)


def _insights(
    config_path: Path,
    cfg: AppConfig,
    conn: sqlite3.Connection,
    http: httpx.Client,
    secrets: Secrets,
    notify: Notify | None,
) -> InsightsCollector | None:
    """The insights collector for the enabled YouTube commentary accounts (CLP-154); None
    without any. Raises ConfigError for an invalid accounts.yaml. Logs only the names of
    missing settings, never values."""
    from clipper.insights.analytics import YouTubeAnalytics
    from clipper.insights.collect import InsightsCollector
    from clipper.insights.public import PublicYouTube
    from clipper.posting.youtube import OAuthClient

    accounts = _insights_accounts(config_path, cfg)
    if not accounts:
        return None
    key = secrets.youtube_api_key  # the monitor's key (owner ruling 2): one key, one quota
    public = None
    if key is not None and key.get_secret_value().strip():
        public = PublicYouTube(http, SecretStr(key.get_secret_value().strip()))
    else:
        logger.warning(
            "insights: YOUTUBE_API_KEY is not set; public numbers and hand uploads are off"
        )
    client_id = secrets.youtube_oauth_client_id
    analytics = YouTubeAnalytics(
        http,
        OAuthClient(
            client_id=client_id.get_secret_value() if client_id else "",
            client_secret=secrets.youtube_oauth_client_secret,
        ),
    )
    return InsightsCollector(conn, accounts, public, analytics, notify=notify)


@app.command("run-monitor")
def run_monitor(
    ctx: typer.Context,
    once: Annotated[bool, typer.Option(help="Run a single poll cycle, then exit.")] = False,
    creator: Annotated[
        list[str] | None,
        typer.Option("--creator", help="Only poll this creator (repeatable)."),
    ] = None,
    first_run: Annotated[
        FirstRun | None,
        typer.Option(
            "--first-run", help="Override first_run_mode for creators polled the first time."
        ),
    ] = None,
    media_dir: Annotated[
        Path, typer.Option(envvar="CLIPPER_MEDIA_DIR", help="Per-job media the janitor cleans.")
    ] = jobs.DEFAULT_MEDIA_ROOT,
) -> None:
    """Poll creators 24/7 and enqueue new content. Each cycle also makes the day's job of
    each commentary channel (commentary.yaml) once its run_at has passed. Between polls, the
    janitor applies the retention and disk budget settings to the media dir at most once an
    hour (the disk budget also counts the models dir, CLIPPER_MODELS_DIR, which it only
    reads). Then, at most once an hour, the insights job stores the commentary channels'
    numbers and sends the weekly summaries (CLP-154).

    SIGTERM/SIGINT finish the current creator's poll, then exit."""
    from clipper.janitor import Janitor
    from clipper.notify import log_notify
    from clipper.pipeline.transcribe import models_dir
    from clipper.pipeline.ytdlp import YtDlpError

    app_ctx = _app(ctx)
    try:
        cfg = load_config(app_ctx.config_path)
        secrets = Secrets()
        targets = _commentary_targets(app_ctx.config_path, cfg)
    except ConfigError as exc:
        _fail(str(exc))
    except ValidationError as exc:
        _fail(f"run-monitor: {exc}")
    creators = list(cfg.creators)
    if creator:
        try:
            creators = list({c.name: c for c in map(cfg.creator, creator)}.values())
        except KeyError as exc:
            _fail(f"unknown creator: {exc.args[0]}")
    _setup_logging()
    conn = _open_db(app_ctx.db_path)
    stop_event = threading.Event()
    try:
        with _http_client() as http:
            monitor_alert, pings = _monitor_webhooks(http, secrets)
            _preflight("run-monitor", monitor_alert)
            try:
                source = _youtube_source(secrets, http, stop_event)
            except YtDlpError as exc:
                _fail(f"run-monitor: {exc}")
            janitor = Janitor(
                conn, cfg, media_dir, monitor_alert or log_notify, models_dir=models_dir()
            )
            try:
                insights = _insights(
                    app_ctx.config_path, cfg, conn, http, secrets, pings or log_notify
                )
            except ConfigError as exc:
                logger.error("insights are off: %s", exc)
                insights = None
            monitor = YouTubeMonitor(
                conn,
                cfg,
                source,
                first_run_mode=first_run,
                stop=stop_event,
                janitor=_after_cycle(janitor.tick, insights.tick if insights else None),
                commentary=targets,
            )
            if once:
                report = monitor.run_cycle(creators)
                _print_cycle(report)
                if report.errors:
                    raise typer.Exit(code=1)
                return

            def request_stop(*_: object) -> None:
                stop_event.set()  # ends the sleep and kills a running yt-dlp child

            previous = {
                sig: signal.signal(sig, request_stop) for sig in (signal.SIGTERM, signal.SIGINT)
            }
            try:
                monitor.run_forever(creators)
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
    finally:
        conn.close()


def _insights_setup(ctx: typer.Context) -> tuple[AppContext, AppConfig, Secrets]:
    app_ctx = _app(ctx)
    try:
        cfg = load_config(app_ctx.config_path)
        secrets = Secrets()
    except ConfigError as exc:
        _fail(str(exc))
    except ValidationError as exc:
        _fail(f"insights: {exc}")
    _setup_logging()
    return app_ctx, cfg, secrets


@insights_app.command("collect")
def insights_collect(ctx: typer.Context) -> None:
    """Collect channel insights once, now: every Short on each commentary channel, public
    numbers with YOUTUBE_API_KEY, Analytics with each account's refresh token. run-monitor
    does this hourly by itself. Sends no weekly summary."""
    app_ctx, cfg, secrets = _insights_setup(ctx)
    conn = _open_db(app_ctx.db_path)
    try:
        with _http_client() as http:
            try:
                collector = _insights(app_ctx.config_path, cfg, conn, http, secrets, None)
            except ConfigError as exc:
                _fail(str(exc))
            if collector is None:
                typer.echo("no enabled YouTube commentary accounts")
                return
            result = collector.run()
    finally:
        conn.close()
    typer.echo(
        f"insights: {result.channel_rows} channel row(s), {result.post_rows} video row(s),"
        f" {len(result.errors)} error(s)"
    )
    for error in result.errors:
        typer.echo(f"{error['account']}: {error.get('step', '-')}: {error['error']}", err=True)
    if result.errors:
        raise typer.Exit(code=1)


@insights_app.command("weekly")
def insights_weekly(ctx: typer.Context) -> None:
    """Print each channel's weekly summary from stored numbers, without sending it."""
    from clipper.insights.weekly import build_summary
    from clipper.jobs.models import utcnow

    app_ctx = _app(ctx)
    try:
        cfg = load_config(app_ctx.config_path)
        accounts = _insights_accounts(app_ctx.config_path, cfg)
    except ConfigError as exc:
        _fail(str(exc))
    if not accounts:
        typer.echo("no enabled YouTube commentary accounts")
        return
    conn = _open_db(app_ctx.db_path)
    try:
        now = utcnow()
        for account in accounts:
            typer.echo(build_summary(conn, account, now))
            typer.echo("")
    finally:
        conn.close()


@insights_app.command("tag")
def insights_tag(
    ctx: typer.Context,
    video_id: Annotated[str, typer.Argument(help="The YouTube video id, e.g. 2BpbZneO_To.")],
    pairs: Annotated[
        list[str] | None,
        typer.Argument(help="key=value tags; keys not given stay as they are, or 'unknown'."),
    ] = None,
) -> None:
    """Tag a Short by video id, e.g. a hand upload: `clipper insights tag 2BpbZneO_To
    hook_type=question topic="gta vi"`. Keys: hook_type, structure, palette, length_bucket,
    clip_share, streamers, topic, publish_hour."""
    from clipper.accounts import accounts_path, load_accounts
    from clipper.insights import repo as insights_repo
    from clipper.insights.tags import TAG_KEYS, owner_tags, parse_pairs

    app_ctx = _app(ctx)
    if not pairs:
        _fail(f"give at least one key=value; keys: {', '.join(TAG_KEYS)}")
    try:
        supplied = parse_pairs(pairs)
    except ValueError as exc:
        _fail(str(exc))
    conn = _open_db(app_ctx.db_path)
    try:
        video = insights_repo.get_video(conn, video_id)
        timezone = "UTC"
        if video is not None:
            try:
                cfg = load_config(app_ctx.config_path)
                accounts = load_accounts(accounts_path(app_ctx.config_path), cfg).accounts
            except ConfigError:
                accounts = []
            timezone = next((a.timezone for a in accounts if a.id == video.account_id), timezone)
        try:
            tags = owner_tags(conn, video_id, supplied, timezone)
        except ValueError as exc:
            _fail(str(exc))
    finally:
        conn.close()
    if video is None:
        typer.echo(f"{video_id} is not known to the insights job yet; tags are kept for it")
    for key in TAG_KEYS:
        typer.echo(f"{key}={tags.get(key, 'unknown')}")


def _open_db(db_path: Path) -> sqlite3.Connection:
    try:
        conn = connect(db_path)
        try:
            migrate(conn)
        except BaseException:
            conn.close()
            raise
    except (sqlite3.Error, OSError, MigrationError) as exc:
        _fail(f"cannot open database {db_path}: {exc}")
    return conn


def _posting_config(conn: sqlite3.Connection, config_path: Path) -> PostingConfig:
    """Accounts and campaigns for the worker (CLP-97). Checked now (a bad config stops the
    worker) and reloaded whenever a file changes."""
    from clipper.campaigns import PostingConfig

    live = PostingConfig(config_path)
    try:
        live.current()
    except ConfigError as exc:
        conn.close()
        _fail(str(exc))
    return live


def _webhook(
    http: httpx.Client, value: SecretStr | None, name: str, *, strict: bool = True
) -> Notify | None:
    """The Discord webhook `name` holds, None when unset. A malformed URL stops the worker;
    the monitor (`strict=False`) logs it, by name only, and treats it as unset."""
    from clipper.notify import DiscordWebhook

    if value is None or not value.get_secret_value().strip():
        return None
    try:
        return DiscordWebhook(value.get_secret_value().strip(), http)
    except ValueError:
        problem = f"{name} must be a https://discord.com/api/webhooks/... URL"
        if strict:
            _fail(problem)
        logger.error("run-monitor: %s; ignoring it", problem)
        return None


def _monitor_webhooks(http: httpx.Client, secrets: Secrets) -> tuple[Notify | None, Notify | None]:
    """The monitor's (alerts, pings) webhooks, each URL parsed once. Alerts: the worker's
    alert webhook (DISCORD_ALERTS_WEBHOOK_URL, else DISCORD_WEBHOOK_URL), else None. Pings
    (the weekly insights summary, CLP-154): DISCORD_WEBHOOK_URL, else None. A malformed URL
    is logged once, by name, and never stops detection."""
    name = "DISCORD_ALERTS_WEBHOOK_URL"
    alerts = _webhook(http, secrets.discord_alerts_webhook_url, name, strict=False)
    pings = _webhook(http, secrets.discord_webhook_url, "DISCORD_WEBHOOK_URL", strict=False)
    return alerts or pings, pings


def _alert_webhook(http: httpx.Client, secrets: Secrets) -> Notify | None:
    """The monitor's alert webhook (see `_monitor_webhooks`)."""
    return _monitor_webhooks(http, secrets)[0]


def _preflight(service: str, alert: Notify | None) -> None:
    """Doctor's Deno solver check, once at boot (CLP-129): logs and alerts, never stops.
    The log fallback (`log_notify`) counts as no alert: it would repeat the ERROR line."""
    try:
        from clipper import doctor
        from clipper.notify import log_notify

        doctor.startup_check(service, None if alert is log_notify else alert)
    except Exception:
        logger.exception("%s: the Deno solver check crashed", service)


def _notifiers(http: httpx.Client) -> tuple[Notify, Notify]:
    """Discord webhooks for submission pings and missed-deadline alerts. Pings go to
    DISCORD_WEBHOOK_URL, alerts to DISCORD_ALERTS_WEBHOOK_URL (else the ping webhook);
    without either, messages go to the log. A malformed URL stops the worker."""
    from clipper.notify import log_notify

    try:
        secrets = Secrets()
    except ValidationError as exc:
        _fail(f"run-worker: {exc}")

    notify = _webhook(http, secrets.discord_webhook_url, "DISCORD_WEBHOOK_URL")
    alert = _webhook(http, secrets.discord_alerts_webhook_url, "DISCORD_ALERTS_WEBHOOK_URL")
    if notify is None:
        logger.warning("DISCORD_WEBHOOK_URL is not set: campaign submission pings go to the log")
    return notify or log_notify, alert or notify or log_notify


@app.command("run-worker")
def run_worker(
    ctx: typer.Context,
    media_dir: Annotated[
        Path, typer.Option(envvar="CLIPPER_MEDIA_DIR", help="Per-job stage artifacts.")
    ] = jobs.DEFAULT_MEDIA_ROOT,
    worker_id: Annotated[
        str | None,
        typer.Option(envvar="CLIPPER_WORKER_ID", help="Claim id (default: unique per process)."),
    ] = None,
    recover_id: Annotated[
        str | None,
        typer.Option(
            help="Release jobs and uploading posts claimed by this dead worker id before starting."
        ),
    ] = None,
    poll_seconds: Annotated[float, typer.Option(min=0.1, help="Idle sleep.")] = (
        jobs.DEFAULT_POLL_SECONDS
    ),
    once: Annotated[
        bool,
        typer.Option(help="Run due commentary review work and one stage of one job, then exit."),
    ] = False,
    review_url: Annotated[
        str | None,
        typer.Option(
            envvar="CLIPPER_REVIEW_URL",
            help="The review app's base URL, linked in the daily commentary ping.",
        ),
    ] = None,
) -> None:
    """Process queued jobs through the clip pipeline."""
    if recover_id is not None and not recover_id.isprintable():
        _fail("run-worker: --recover-id must not contain control characters")
    from clipper.commentary.ping import review_url as checked_review_url

    try:
        # A value of only spaces (an emptied .env line) means unset, as an empty one does.
        base_url = checked_review_url(review_url) if review_url and review_url.strip() else None
    except ValueError as exc:
        _fail(f"run-worker: {exc}")
    from clipper.accounts import accounts_by_id

    app_ctx = _app(ctx)
    try:
        cfg = load_config(app_ctx.config_path)
        # Read once at start (CLP-106): restart the worker after editing accounts.yaml.
        accounts = accounts_by_id(app_ctx.config_path, cfg)
    except ConfigError as exc:
        _fail(str(exc))
    _setup_logging()
    conn = _open_db(app_ctx.db_path)
    worker = jobs.Worker(
        conn=conn,
        config=cfg,
        worker_id=worker_id or jobs.default_worker_id(),
        stages=build_stages(),
        media_root=media_dir,
        commentary_stages=build_commentary_stages(),
    )
    from clipper.campaigns import LiveCampaigns
    from clipper.jobs.worker import ChainedPasses
    from clipper.posting.scheduler import publish_guard
    from clipper.submissions import SubmissionPass

    live = _posting_config(conn, app_ctx.config_path)
    http = _http_client()
    notify, alert = _notifiers(http)
    _preflight("run-worker", alert)
    worker.alert = alert
    # The posting pass runs on its own thread (CLP-105), so it gets its own connection;
    # check_same_thread=False only because `recover` uses it here before that thread starts.
    # The guard and the submission pass run on that thread too, so they use it as well.
    # Its upload heartbeat opens one more, per upload.
    db_path = app_ctx.db_path
    try:
        posting_conn = connect(db_path, check_same_thread=False)
    except (sqlite3.Error, OSError) as exc:
        http.close()
        conn.close()
        _fail(f"cannot open database {db_path}: {exc}")
    stop = threading.Event()
    # Platforms without a registered publisher keep their due posts scheduled.
    publishers = _publishers(app_ctx.config_path, cfg)
    posting = PostingStage(
        conn=posting_conn,
        publishers=publishers,
        worker_id=worker.worker_id,
        media_root=media_dir,
        guard=publish_guard(posting_conn, live, media_dir.resolve()),
        connect=lambda: connect(db_path, busy_timeout_ms=HEARTBEAT_BUSY_MS),
        stop=stop,
        accounts=accounts,
    )
    submitting = SubmissionPass(posting_conn, LiveCampaigns(live), notify, alert)
    worker.posting = ChainedPasses([posting, submitting])
    # Commentary review (CLP-149b) runs on the job thread with the worker's connection:
    # the daily ready ping to the pings webhook, then one "regenerate with note" request.
    from clipper.commentary.ping import ReadyPing
    from clipper.pipeline.commentary_regenerate import RegeneratePass

    worker.review = ChainedPasses(
        [
            ReadyPing(conn, notify, review_url=base_url),
            RegeneratePass(
                conn=conn, config=cfg, worker_id=worker.worker_id, media_root=media_dir,
                alert=alert,
            ),
        ]
    )  # fmt: skip
    try:
        if recover_id:
            worker.recover(recover_id)
        if once:
            if not worker.run_once():
                typer.echo("no due jobs")
            return
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        worker.run_forever(stop, poll_seconds=poll_seconds)
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None
    finally:
        # A posting thread that outlived an interrupt may still be using its connection,
        # the publishers and the webhook client; leave those to process exit rather than
        # close them under the thread.
        if not worker.posting_running:
            for publisher in publishers.values():
                close = getattr(publisher, "close", None)
                if callable(close):
                    close()
            posting_conn.close()
            http.close()
        conn.close()


def _posting_accounts(config_path: Path, cfg: AppConfig) -> list[Account]:
    """The accounts from accounts.yaml (CLP-91); none when the file is missing."""
    from clipper.accounts import accounts_path, load_accounts

    try:
        return list(load_accounts(accounts_path(config_path), cfg).accounts)
    except ConfigError as exc:
        _fail(str(exc))


@app.command("meta-tokens")
def meta_tokens(ctx: typer.Context) -> None:
    """Check the Facebook and Instagram account tokens: valid, and when they expire.

    Exits 1 when a token is missing, invalid or expires within 7 days. Prints names and
    dates only, never a token."""
    from clipper.jobs.models import utcnow
    from clipper.publish.meta import GraphClient, token_report

    try:
        cfg = load_config(_app(ctx).config_path)
    except ConfigError as exc:
        _fail(str(exc))
    accounts = [
        a
        for a in _posting_accounts(_app(ctx).config_path, cfg)
        if a.enabled and a.platform in ("facebook", "instagram")
    ]
    if not accounts:
        typer.echo("no facebook or instagram accounts")
        return
    healthy = True
    with _http_client() as http:
        client = GraphClient(http)
        for account in accounts:
            ok, line = token_report(client, account.id, utcnow())
            healthy = healthy and ok
            typer.echo(f"{account.id} {account.platform}: {line}")
    if not healthy:
        raise typer.Exit(code=1)


def _publishers(config_path: Path, cfg: AppConfig) -> dict[str, Publisher]:
    """Publishers for the platforms the accounts config posts to (CLP-93). The worker has
    already checked the accounts config (`_posting_config` stops it when invalid); if the
    file turns invalid in between, posting is off rather than the worker stopping."""
    from clipper.accounts import accounts_path, load_accounts
    from clipper.posting.publishers import build_publishers

    try:
        accounts = load_accounts(accounts_path(config_path), cfg)
    except ConfigError as exc:
        logging.getLogger(__name__).error("posting is off: %s", exc)
        return {}
    return build_publishers(accounts, Secrets())


def _trusts_every_client(forwarded_allow_ips: str) -> bool:
    """'*' or any prefix-length-0 network (0.0.0.0/0, ::/0, ...) trusts X-Forwarded-For from
    anyone, letting clients spoof their IP and dodge the per-IP login throttle."""
    for part in (p.strip() for p in forwarded_allow_ips.split(",")):
        if part == "*":
            return True
        try:
            if ipaddress.ip_network(part, strict=False).prefixlen == 0:
                return True
        except ValueError:
            continue
    return False


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


@app.command("run-review")
def run_review(
    ctx: typer.Context,
    host: Annotated[str, typer.Option(help="Interface to bind.")] = "0.0.0.0",  # noqa: S104
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
    insecure_cookies: Annotated[
        bool,
        typer.Option(
            "--insecure-cookies",
            help=(
                "Drop the Secure cookie flag (plain-HTTP local development only; needs a"
                " loopback --host or CLIPPER_DEV=1)."
            ),
        ),
    ] = False,
    forwarded_allow_ips: Annotated[
        str,
        typer.Option(
            envvar="CLIPPER_FORWARDED_ALLOW_IPS",
            help=(
                "Comma-separated proxy IPs whose X-Forwarded-For is trusted"
                " ('*' and /0 networks refused)."
            ),
        ),
    ] = "127.0.0.1",
    media_dir: Annotated[
        Path, typer.Option(envvar="CLIPPER_MEDIA_DIR", help="Rendered clips (served/exported).")
    ] = jobs.DEFAULT_MEDIA_ROOT,
    output_dir: Annotated[
        Path, typer.Option(envvar="CLIPPER_OUTPUT_DIR", help="Export root (ready/ lives here).")
    ] = DEFAULT_OUTPUT_DIR,
) -> None:
    """Serve the clip review web app."""
    import uvicorn

    from clipper.review.app import create_app

    if _trusts_every_client(forwarded_allow_ips):
        _fail(
            "run-review: --forwarded-allow-ips must list proxy IPs explicitly,"
            " not '*' or a /0 network"
        )
    if insecure_cookies and not _is_loopback(host) and os.environ.get("CLIPPER_DEV") != "1":
        _fail(
            f"run-review: --insecure-cookies is only allowed on a loopback --host"
            f" (got {host!r}) or with CLIPPER_DEV=1"
        )
    try:
        config = load_config(_app(ctx).config_path)  # content types for the faces check
    except ConfigError as exc:
        _fail(f"run-review: {exc}")
    accounts = _posting_accounts(_app(ctx).config_path, config)  # approve schedules on these
    try:
        secrets = Secrets()
        application = create_app(
            password_hash=secrets.require("REVIEW_PASSWORD_HASH"),
            session_secret=secrets.require("SESSION_SECRET"),
            db_path=_app(ctx).db_path,
            secure_cookies=not insecure_cookies,
            media_root=media_dir.resolve(),
            output_dir=output_dir.resolve(),
            rclone_remote=secrets.rclone_remote,
            config=config,
            accounts=accounts,
        )
    except (MissingSecretError, ValidationError, ValueError) as exc:
        _fail(f"run-review: {exc}")
    _setup_logging()
    uvicorn.run(
        application,
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips=forwarded_allow_ips,
    )


@app.command("export-pending")
def export_pending_cmd(
    ctx: typer.Context,
    media_dir: Annotated[
        Path, typer.Option(envvar="CLIPPER_MEDIA_DIR", help="Rendered clips.")
    ] = jobs.DEFAULT_MEDIA_ROOT,
    output_dir: Annotated[
        Path, typer.Option(envvar="CLIPPER_OUTPUT_DIR", help="Export root (ready/ lives here).")
    ] = DEFAULT_OUTPUT_DIR,
) -> None:
    """Export (or retry) every approved clip that has not been exported yet."""
    from clipper.export import export_pending
    from clipper.jobs.models import utcnow

    try:
        remote = Secrets().rclone_remote
    except ValidationError as exc:
        _fail(f"export-pending: {exc}")
    _setup_logging()
    conn = _open_db(_app(ctx).db_path)
    try:
        results = export_pending(
            conn,
            output_dir=output_dir.resolve(),
            media_root=media_dir.resolve(),
            now=utcnow(),
            rclone_remote=remote,
        )
    finally:
        conn.close()
    failed = [r for r in results if r.status == "failed"]
    for result in results:
        detail = f": {result.error}" if result.error else ""
        typer.echo(f"clip {result.clip_id} v{result.version}: {result.status}{detail}")
    typer.echo(f"{len(results) - len(failed)} exported, {len(failed)} failed")
    if failed:
        raise typer.Exit(code=1)


@app.command("hash-password")
def hash_password() -> None:
    """Prompt for the review password and print its bcrypt hash for REVIEW_PASSWORD_HASH."""
    import bcrypt

    from clipper.review.app import BCRYPT_MAX_BYTES

    password = typer.prompt(
        "Review password",
        hide_input=True,
        confirmation_prompt=True,
        default="",
        show_default=False,
    )
    raw = password.encode("utf-8")
    if not raw:
        _fail("password must not be empty")
    if len(raw) > BCRYPT_MAX_BYTES:
        _fail(f"password must be at most {BCRYPT_MAX_BYTES} bytes (bcrypt limit)")
    hashed = bcrypt.hashpw(raw, bcrypt.gensalt()).decode("ascii")
    typer.echo(hashed)
    typer.echo(
        "Add it to .env wrapped in single quotes, because Docker Compose interpolates '$':\n"
        "  REVIEW_PASSWORD_HASH='<hash>'",
        err=True,
    )


@app.command("enqueue")
def enqueue(
    ctx: typer.Context,
    url: Annotated[str, typer.Argument(help="YouTube or Twitch video URL.")],
    creator: Annotated[str, typer.Option(help="Creator name to record.")] = MANUAL_CREATOR,
    retry: Annotated[bool, typer.Option(help="Requeue the job if it failed/was skipped.")] = False,
) -> None:
    """Queue a single video for clipping."""
    try:
        ref = parse_source_url(url)
    except InvalidSourceURL as exc:
        _fail(f"invalid URL: {exc}")
    if not re.fullmatch(CREATOR_NAME_PATTERN, creator):
        _fail(f"invalid creator name: {creator!r}")
    conn = _open_db(_app(ctx).db_path)
    requeued = False
    try:
        job, created = jobs.enqueue(conn, ref, jobs.utcnow(), creator=creator)
        if retry and job.status in jobs.RETRYABLE:
            job, requeued = jobs.requeue(conn, job.id, jobs.utcnow()), True
    except (sqlite3.Error, jobs.JobConflict) as exc:
        _fail(f"enqueue failed: {exc}")
    finally:
        conn.close()
    if created:
        typer.echo(f"queued job {job.id}: {ref.platform} {ref.item_id}")
    elif requeued:
        typer.echo(f"requeued job {job.id} ({job.status})")
    elif job.status in jobs.RETRYABLE:
        typer.echo(f"job {job.id} is {job.status} (terminal); use --retry to requeue it")
    elif job.status in jobs.TERMINAL:
        typer.echo(f"job {job.id} is {job.status} (terminal); nothing to do")
    else:
        typer.echo(f"already queued: job {job.id} ({job.status})")


@app.command("bench-transcribe")
def bench_transcribe(
    audio: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, readable=True, help="Audio file.")
    ],
    models: Annotated[
        str, typer.Option(help="Comma-separated local Whisper model names.")
    ] = "large-v3-turbo,large-v3",
    compute_type: Annotated[str, typer.Option(help="int8, int8_float16, float16, float32.")] = (
        "int8"
    ),
    cpu_threads: Annotated[int, typer.Option(help="CPU threads per model run.")] = 4,
    language: Annotated[
        str | None, typer.Option(help="Language code (e.g. tl); default: auto-detect.")
    ] = None,
) -> None:
    """Compare local Whisper models: real-time factor and a transcript preview each.

    Runs the pipeline's own child process (model load included), on the whole file."""
    import time

    from clipper.config import Settings
    from clipper.jobs import PermanentError
    from clipper.pipeline import transcribe as tr
    from clipper.pipeline.common import MediaError, strip_control

    try:
        settings = [
            Settings(
                whisper_model=m.strip(),
                whisper_compute_type=compute_type,
                whisper_cpu_threads=cpu_threads,
            )
            for m in models.split(",")
        ]
    except ValidationError as exc:
        problems = "; ".join(e["msg"] for e in exc.errors())
        _fail(f"invalid model, compute type or thread count: {problems}")
    if language is not None and not re.fullmatch(r"[a-z]{2,3}", language):
        _fail(f"invalid language code: {language!r}")
    try:
        duration = tr.probe_duration(audio)
        if duration <= 0:
            _fail(f"bench-transcribe: {audio.name} has no audio")
        for s in settings:
            backend = tr.FasterWhisperTranscriber(
                model=s.whisper_model,
                compute_type=s.whisper_compute_type,
                cpu_threads=s.whisper_cpu_threads,
            )
            backend.ensure_model()  # a first-run download is not timed
            started = time.monotonic()
            result = backend.transcribe(
                audio.resolve(),
                language=language,
                timeout_s=tr.call_timeout(backend, duration),
            )
            rtf = (time.monotonic() - started) / duration
            text = strip_control(" ".join(seg.text for seg in result.segments))
            typer.echo(f"{s.whisper_model}  rtf={rtf:.3f}  words={len(result.words)}")
            typer.echo(f"  {text[:300]}")
    except (PermanentError, MediaError, tr.BilledChunkError) as exc:
        _fail(f"bench-transcribe: {exc}")


def _http_client() -> httpx.Client:
    import httpx

    from clipper.sources.youtube import HTTP_TIMEOUT

    return httpx.Client(timeout=HTTP_TIMEOUT, follow_redirects=False)


def _youtube_provider(
    secrets: Secrets, http: httpx.Client, cancel: threading.Event | None = None
) -> MetadataProvider:
    """Data API with YOUTUBE_API_KEY, else keyless yt-dlp (honours the yt-dlp cookie and
    proxy env). A seam for tests."""
    from clipper.pipeline.ytdlp import YtDlp, run_command
    from clipper.sources.youtube import metadata_provider

    return metadata_provider(secrets, http, YtDlp.from_env(run_command, cancel=cancel))


def _describe(result: Resolved) -> str:
    head = f"{result.creator}: {result.platform} {result.handle}"
    if result.error is not None:
        return f"{head}: error: {result.error}"
    if not result.changed:
        return f"{head} -> {result.new} (unchanged)"
    return f"{head} -> {result.new} ({f'was {result.old}' if result.old else 'new'})"


@app.command("resolve")
def resolve(
    ctx: typer.Context,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what would change; write nothing.")
    ] = False,
) -> None:
    """Resolve creator handles to stable channel / user IDs (written into creators.yaml),
    and each commentary channel's games and pinned Twitch streamers to Twitch game and user
    IDs (written into commentary.yaml, CLP-144).

    Twitch IDs are resolved only when TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET are set.
    Exits non-zero if any lookup failed; the others are still written."""
    from clipper.accounts import AccountsConfig, accounts_path, load_accounts
    from clipper.commentary.config import CommentaryConfig, commentary_path, load_commentary
    from clipper.pipeline.ytdlp import YtDlpError
    from clipper.resolve import resolve_commentary, resolve_twitch, resolve_youtube, write_ids

    path = _app(ctx).config_path
    commentary_file = commentary_path(path)
    try:
        cfg = load_config(path)
        secrets = Secrets()
    except ConfigError as exc:
        _fail(str(exc))
    except ValidationError as exc:
        _fail(f"resolve: {exc}")
    # A broken accounts.yaml or commentary.yaml skips only the commentary half.
    commentary_problem: str | None = None
    try:
        accounts = load_accounts(accounts_path(path), cfg)
        commentary = load_commentary(commentary_file, accounts)
    except ConfigError as exc:
        accounts, commentary = AccountsConfig(), CommentaryConfig()
        commentary_problem = str(exc)
        typer.echo(f"commentary: skipped: {commentary_problem}", err=True)
    twitch_creators = [c for c in cfg.creators if c.twitch is not None]
    twitch_id, twitch_secret = (
        s.get_secret_value() if s else ""
        for s in (secrets.twitch_client_id, secrets.twitch_client_secret)
    )
    with _http_client() as http:
        try:
            provider = _youtube_provider(secrets, http)
        except YtDlpError as exc:
            _fail(f"resolve: {exc}")
        results = resolve_youtube(cfg.creators, provider)
        if twitch_creators and twitch_id and twitch_secret:
            results += resolve_twitch(twitch_creators, http, twitch_id, twitch_secret)
        commentary_results = (
            resolve_commentary(commentary, http, twitch_id, twitch_secret)
            if twitch_id and twitch_secret
            else []
        )
    for result in results:
        typer.echo(_describe(result), err=result.error is not None)
    if twitch_creators and not (twitch_id and twitch_secret):
        typer.echo(
            f"twitch: skipped {len(twitch_creators)} creator(s)"
            " (set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET to resolve user IDs)"
        )
    if provider.quota.units:
        typer.echo(f"YouTube API quota units used: {provider.quota.units}")
    changed = sum(r.changed for r in results)
    if dry_run:
        typer.echo(f"dry run: {changed} id(s) would change; nothing written")
    elif changed:
        try:
            written = write_ids(path, results)
        except (ValueError, OSError) as exc:
            _fail(f"resolve: {exc}")
        typer.echo(f"wrote {written} id(s) to {path}")
    else:
        typer.echo("nothing to write")
    _resolve_commentary_ids(commentary, commentary_file, commentary_results, dry_run, accounts)
    if commentary_problem or any(r.error is not None for r in [*results, *commentary_results]):
        raise typer.Exit(code=1)


def _resolve_commentary_ids(
    commentary: CommentaryConfig,
    path: Path,
    results: Sequence[CommentaryResolved],
    dry_run: bool,
    accounts: AccountsConfig,
) -> None:
    """The commentary half of `clipper resolve` (CLP-144): report each game and pinned
    Twitch streamer, then write the changed ids into commentary.yaml."""
    from clipper.commentary.config import load_commentary
    from clipper.resolve import write_commentary_ids

    games = sum(len(c.games) for c in commentary.channels)
    pins = sum(1 for c in commentary.channels for s in c.streamers if s.twitch is not None)
    if not games and not pins:
        return
    if not results:
        typer.echo(
            f"commentary: skipped {games} game(s) and {pins} pinned streamer(s)"
            " (set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET to resolve them)"
        )
        return
    for r in results:
        head = f"{r.channel}: {r.kind} {r.key}"
        if r.error is not None:
            typer.echo(f"{head}: error: {r.error}", err=True)
        elif not r.changed:
            typer.echo(f"{head} -> {r.new} (unchanged)")
        else:
            typer.echo(f"{head} -> {r.new} ({f'was {r.old}' if r.old else 'new'})")
    changed = sum(r.changed for r in results)
    if dry_run:
        typer.echo(f"dry run: {changed} commentary id(s) would change; nothing written")
    elif changed:
        try:
            written = write_commentary_ids(
                path, results, lambda tmp: load_commentary(tmp, accounts)
            )
        except (ValueError, OSError) as exc:
            _fail(f"resolve: {exc}")
        typer.echo(f"wrote {written} id(s) to {path}")
    else:
        typer.echo(f"{path}: nothing to write")


@app.command("status")
def status() -> None:
    """Show job and clip counts."""
    _not_implemented("CLP-33")


@app.command("retry")
def retry(
    ctx: typer.Context,
    job_id: Annotated[int, typer.Argument(help="Job ID to retry.")],
    media_root: Annotated[
        Path,
        typer.Option(
            envvar="CLIPPER_MEDIA_DIR", help="Per-job stage artifacts (render failure counts)."
        ),
    ] = jobs.DEFAULT_MEDIA_ROOT,
) -> None:
    """Re-queue a failed or skipped job, with fresh render tries for every clip."""
    from clipper.pipeline.render_clips import clear_failures

    conn = _open_db(_app(ctx).db_path)
    try:
        job = jobs.get_job(conn, job_id)
        if job is None:
            _fail(f"job {job_id} not found")
        if job.status not in jobs.RETRYABLE:
            _fail(f"job {job_id} is {job.status}; only failed/skipped jobs can be retried")
        try:  # before the requeue, while no worker can touch the job
            clear_failures(media_root.resolve() / job.ref.key)  # the key is a validated SourceRef
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            typer.echo(f"warning: render failure counts not cleared: {reason}", err=True)
        job = jobs.requeue(conn, job_id, jobs.utcnow())
    except (sqlite3.Error, jobs.JobConflict) as exc:
        _fail(f"retry failed: {exc}")
    finally:
        conn.close()
    typer.echo(f"requeued job {job.id} ({job.status})")
