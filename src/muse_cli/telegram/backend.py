"""The shared muse-cli operations used by Telegram handlers."""

from .. import cli
from ..cli import (  # noqa: F401 - interface used by tgbot
    AUTO_ALLOW_ONCE_ON,
    DEFAULT_PROFILE,
    activate_profile,
    cancel_turn,
    cli_cmd,
    decide_approval,
    deliver,
    ensure_config_dir,
    event_resources,
    feed_rows,
    fetch_usage,
    file_rows,
    goal_rows,
    idea_execute,
    idea_rows,
    list_profiles,
    load_config,
    out,
    raw_call,
    resource_identity,
    run_wait,
    save_config,
    session_op,
    session_rows,
    session_start,
    status_data,
    summarize_usage,
    task_state,
    usage_lines,
    validate_profile_name,
    wake_vm,
)


def active_profile():
    return cli.PROFILE


def config_dir():
    return cli.CONFIG_DIR


def cookies_file():
    return cli.COOKIES_FILE


def pending_approvals(gateway):
    _, approvals = cli._pending(gateway)
    return approvals
