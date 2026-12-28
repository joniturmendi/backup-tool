#!/usr/bin/env python3
"""Back up a set of folders with restic and/or rsync.

Runs on Windows (rsync through WSL) and Linux (including Termux on Android).
See README.md for the full documentation.
"""

from __future__ import annotations

import argparse
import calendar
import collections
import csv
import io
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

import colorama
import filelock
import requests
import yaml
from dotenv import dotenv_values
from dotenv.parser import parse_stream
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

__version__ = "1.0.0"

SCRIPT_DIR = Path(__file__).resolve().parent

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

SUPPORTED_CONFIG_VERSIONS = ("1",)

RESTIC_BACKUP = "restic-backup"
RESTIC_FORGET = "restic-forget"
RESTIC_CHECK = "restic-check"
RSYNC = "rsync"

# Execution order of the commands.
COMMAND_ORDER = (RESTIC_BACKUP, RESTIC_FORGET, RESTIC_CHECK, RSYNC)
RESTIC_COMMANDS = (RESTIC_BACKUP, RESTIC_FORGET, RESTIC_CHECK)

GROUP_RESTIC = "restic"
GROUP_RSYNC = "rsync"
COMMAND_GROUPS = {
    RESTIC_BACKUP: GROUP_RESTIC,
    RESTIC_FORGET: GROUP_RESTIC,
    RESTIC_CHECK: GROUP_RESTIC,
    RSYNC: GROUP_RSYNC,
}

DISPLAY_NAMES = {
    RESTIC_BACKUP: "restic backup",
    RESTIC_FORGET: "restic forget",
    RESTIC_CHECK: "restic check",
    RSYNC: "rsync",
}

SCHEDULE_KEYS = {
    RESTIC_BACKUP: "resticBackup",
    RESTIC_FORGET: "resticForget",
    RESTIC_CHECK: "resticCheck",
    RSYNC: "rsync",
}

DEFAULT_RESTIC_FORGET_ARGS = ("--keep-daily=7", "--keep-weekly=8", "--keep-monthly=12")
DEFAULT_SSH_PORT = 22
DEFAULT_HEALTHCHECKS_BASE_URL = "https://hc-ping.com"

DEFAULT_CONFIG_FILE = "config.yaml"
DEFAULT_HISTORY_FILE = "run-history.csv"
DEFAULT_LOG_DIR = "logs"
LOCK_FILE = "backup.lock"

INTERVAL_RE = re.compile(r"^[1-9][0-9]*[dwmy]$")
WINDOWS_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
URL_PASSWORD_RE = re.compile(r"(://[^/:@\s]*:)[^/\s]*@")

HISTORY_COLUMNS = ["started_at", "command", "result", "exit_code", "duration_seconds"]
RESULT_SUCCESS = "SUCCESS"
RESULT_FAILURE = "FAILURE"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CANNOT_START = 127

LOG_FORMAT = "[%(asctime)s] [%(levelname)s] %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
LOG_FILE_TIMESTAMP_FORMAT = "%Y-%m-%d_%H-%M-%S"

PING_TIMEOUT_SECONDS = 10
PING_RETRIES = 3
PING_BODY_MAX_BYTES = 100 * 1024
SECRET_MASK = "****"

# How long an interrupted command gets to exit by itself (e.g. so that restic can
# finish its current uploads and remove its repo lock) before it is killed.
STOP_GRACE_SECONDS = 60

SUCCESS = 25
logging.addLevelName(SUCCESS, "SUCCESS")

LOG = logging.getLogger("backup")


# --------------------------------------------------------------------------- #
# Config validation (pure)
# --------------------------------------------------------------------------- #

STRING_FIELDS = (
    "logPath",
    "resticRepo",
    "resticPasswordFile",
    "resticEnvFile",
    "nasHost",
    "nasUser",
    "sshKeyPath",
    "rsyncTargetFolder",
    "healthchecksPingKey",
    "healthchecksBaseUrl",
    "historyFile",
)
STRING_LIST_FIELDS = (
    "resticBackupExtraArgs",
    "resticForgetArgs",
    "resticCheckExtraArgs",
    "rsyncExtraArgs",
)
KNOWN_FIELDS = frozenset(
    ("version", "backupPaths", "nasSSHPort", "schedule", *STRING_FIELDS, *STRING_LIST_FIELDS)
)

RESTIC_REQUIRED_FIELDS = ("resticRepo", "resticPasswordFile")
RSYNC_REQUIRED_FIELDS = ("nasHost", "nasUser", "sshKeyPath", "rsyncTargetFolder")
MONITOR_REQUIRED_FIELDS = ("healthchecksPingKey",)


class ConfigError(Exception):
    """The config file is missing, unreadable or invalid."""

    def __init__(self, errors: str | Sequence[str]):
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__("; ".join(self.errors))


def describe_value(value: object) -> str:
    """Describe a config value and its type for error messages."""
    if value is None:
        return "null"
    return f"{value!r} ({type(value).__name__})"


def check_config_version(raw: Mapping) -> str:
    """Validate the `version` field. Raises ConfigError if missing or unsupported."""
    supported = ", ".join(f'"{v}"' for v in SUPPORTED_CONFIG_VERSIONS)
    if "version" not in raw:
        raise ConfigError(f"field 'version' is missing (supported versions: {supported})")
    version = raw["version"]
    if not isinstance(version, str) or version not in SUPPORTED_CONFIG_VERSIONS:
        raise ConfigError(
            f"field 'version' has an unsupported value {describe_value(version)} "
            f"(supported versions: {supported}; the version must be a quoted string)"
        )
    return version


def migrate_config(raw: Mapping) -> dict:
    """Convert a config of any supported version to the current structure (in memory).

    Only version "1" exists so far, so there is nothing to convert yet. When a new
    version is introduced, add the conversion from the previous one here.
    """
    check_config_version(raw)
    return dict(raw)


def windows_path_error(path: str) -> str | None:
    """Return why `path` is not an absolute Windows path with a drive letter, or None."""
    if path.startswith(("\\\\", "//")):
        return "UNC paths (\\\\server\\share) are not supported"
    if not WINDOWS_DRIVE_PATH_RE.match(path):
        return "must be an absolute path with a drive letter (e.g. C:\\Users\\example\\Documents)"
    return None


def validate_config(
    raw: object, commands: Iterable[str], monitor: bool, is_windows: bool
) -> dict:
    """Validate the loaded YAML config and return it with the defaults applied.

    `commands` are the command slugs provided in the args: they decide which fields
    are required. Every field that is present is validated, whatever the commands.
    Raises ConfigError with every problem found.
    """
    if not isinstance(raw, Mapping):
        raise ConfigError(
            f"the config file must contain a mapping of fields, found {describe_value(raw)}"
        )
    raw = migrate_config(raw)  # validates `version` first
    commands = set(commands)
    errors: list[str] = []

    for key in raw:
        if key not in KNOWN_FIELDS:
            errors.append(f"unknown field {str(key)!r}")

    # backupPaths
    if "backupPaths" not in raw:
        errors.append("field 'backupPaths' is missing")
    else:
        paths = raw["backupPaths"]
        if not isinstance(paths, list) or not paths:
            errors.append(
                f"field 'backupPaths' must be a non-empty list of strings, found {describe_value(paths)}"
            )
        else:
            for i, path in enumerate(paths):
                if not isinstance(path, str) or not path.strip():
                    errors.append(
                        f"field 'backupPaths' item {i} must be a non-empty string, found {describe_value(path)}"
                    )
                elif is_windows:
                    problem = windows_path_error(path)
                    if problem:
                        errors.append(f"field 'backupPaths' item {i} ({path!r}): {problem}")

    for name in STRING_FIELDS:
        if name in raw:
            value = raw[name]
            if not isinstance(value, str) or not value.strip():
                errors.append(f"field {name!r} must be a non-empty string, found {describe_value(value)}")

    base_url = raw.get("healthchecksBaseUrl")
    if isinstance(base_url, str) and base_url.strip():
        if not base_url.startswith(("http://", "https://")):
            errors.append(
                f"field 'healthchecksBaseUrl' must start with http:// or https://, found {base_url!r}"
            )

    for name in STRING_LIST_FIELDS:
        if name in raw:
            value = raw[name]
            if not isinstance(value, list):
                errors.append(f"field {name!r} must be a list of strings, found {describe_value(value)}")
                continue
            for i, item in enumerate(value):
                if not isinstance(item, str):
                    errors.append(f"field {name!r} item {i} must be a string, found {describe_value(item)}")

    if "nasSSHPort" in raw:
        port = raw["nasSSHPort"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            errors.append(
                f"field 'nasSSHPort' must be an integer between 1 and 65535, found {describe_value(port)}"
            )

    if "schedule" in raw:
        schedule = raw["schedule"]
        if not isinstance(schedule, Mapping):
            errors.append(f"field 'schedule' must be a mapping, found {describe_value(schedule)}")
        else:
            valid_keys = set(SCHEDULE_KEYS.values())
            for key, value in schedule.items():
                if key not in valid_keys:
                    errors.append(
                        f"unknown field {str(key)!r} in 'schedule' "
                        f"(valid keys: {', '.join(SCHEDULE_KEYS.values())})"
                    )
                elif not isinstance(value, str) or not INTERVAL_RE.match(value):
                    errors.append(
                        f"field 'schedule.{key}' must be an interval like 1d, 2w, 3m or 1y "
                        f"(<positive integer><d|w|m|y>), found {describe_value(value)}"
                    )

    required: list[str] = []
    if commands & set(RESTIC_COMMANDS):
        required += RESTIC_REQUIRED_FIELDS
    if RSYNC in commands:
        required += RSYNC_REQUIRED_FIELDS
    if monitor:
        required += MONITOR_REQUIRED_FIELDS
    for name in required:
        if name not in raw:
            errors.append(f"field {name!r} is missing (required by the provided args)")

    if errors:
        raise ConfigError(errors)

    config = {name: raw.get(name) for name in STRING_FIELDS}
    config["version"] = raw["version"]
    config["backupPaths"] = list(raw["backupPaths"])
    for name in STRING_LIST_FIELDS:
        config[name] = list(raw.get(name, []))
    if "resticForgetArgs" not in raw:
        config["resticForgetArgs"] = list(DEFAULT_RESTIC_FORGET_ARGS)
    config["nasSSHPort"] = raw.get("nasSSHPort", DEFAULT_SSH_PORT)
    config["healthchecksBaseUrl"] = raw.get("healthchecksBaseUrl", DEFAULT_HEALTHCHECKS_BASE_URL)
    config["schedule"] = dict(raw.get("schedule", {}))
    return config


def parse_env_text(text: str) -> dict[str, str]:
    """Parse the content of a restic environment file (KEY=VALUE per line).

    Blank lines and `#` comments are ignored. Raises ValueError with the line number
    of the first malformed line. The line content is never included, since it may
    hold a secret.
    """
    for binding in parse_stream(io.StringIO(text)):
        original = binding.original.string
        leading = original[: len(original) - len(original.lstrip())]
        line = binding.original.line + leading.count("\n")
        if binding.error:
            raise ValueError(f"malformed line {line} (expected KEY=VALUE)")
        if binding.key is not None and binding.value is None:
            raise ValueError(f"malformed line {line} (missing '=' after the variable name)")
    values = dotenv_values(stream=io.StringIO(text), interpolate=False)
    return {key: value for key, value in values.items() if value is not None}


# --------------------------------------------------------------------------- #
# Scheduling (pure)
# --------------------------------------------------------------------------- #


def parse_interval(interval: str) -> tuple[int, str]:
    """Parse an interval like `3m` into (3, "m"). Raises ValueError if invalid."""
    if not isinstance(interval, str) or not INTERVAL_RE.match(interval):
        raise ValueError(f"invalid interval {interval!r} (expected <positive integer><d|w|m|y>)")
    return int(interval[:-1]), interval[-1]


def add_months(day: date, months: int) -> date:
    """Add calendar months, clamping the day to the last day of the target month."""
    total = day.month - 1 + months
    year, month = day.year + total // 12, total % 12 + 1
    last_day = calendar.monthrange(year, month)[1] if 1 <= year <= 9999 else 31
    return date(year, month, min(day.day, last_day))


def add_interval(day: date, interval: str) -> date:
    """Add an interval (`Nd`, `Nw`, `Nm` or `Ny`) to a date. Saturates at date.max."""
    count, unit = parse_interval(interval)
    try:
        if unit == "d":
            return day + timedelta(days=count)
        if unit == "w":
            return day + timedelta(weeks=count)
        if unit == "m":
            return add_months(day, count)
        return add_months(day, 12 * count)
    except (OverflowError, ValueError):
        return date.max


@dataclass(frozen=True)
class DueDecision:
    command: str
    due: bool
    reason: str  # "no-interval", "no-previous-success", "interval-elapsed" or "not-due"
    last_success: date | None = None
    next_due: date | None = None

    def message(self) -> str:
        if self.reason == "no-interval":
            return f"{self.command} due (no interval configured)"
        if self.reason == "no-previous-success":
            return f"{self.command} due (no previous successful run)"
        if self.reason == "interval-elapsed":
            return f"{self.command} due (last success {self.last_success.isoformat()})"
        return (
            f"{self.command} not due (last success {self.last_success.isoformat()}, "
            f"next due {self.next_due.isoformat()})"
        )


def decide_due(
    command: str,
    schedule: Mapping[str, str],
    last_success: Mapping[str, date],
    today: date,
) -> DueDecision:
    """Decide whether a command is due, from its interval and its last successful run."""
    interval = schedule.get(SCHEDULE_KEYS[command])
    if not interval:
        return DueDecision(command, True, "no-interval")
    last = last_success.get(command)
    if last is None:
        return DueDecision(command, True, "no-previous-success")
    next_due = add_interval(last, interval)
    if today >= next_due:
        return DueDecision(command, True, "interval-elapsed", last, next_due)
    return DueDecision(command, False, "not-due", last, next_due)


# --------------------------------------------------------------------------- #
# Run history (pure parsing / formatting)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class HistoryRow:
    started_at: str
    command: str
    result: str
    exit_code: int
    duration_seconds: int

    @property
    def run_date(self) -> date:
        """The calendar date as written in `started_at`, ignoring the UTC offset."""
        return date.fromisoformat(self.started_at[:10])

    def as_record(self) -> list[str]:
        return [
            self.started_at,
            self.command,
            self.result,
            str(self.exit_code),
            str(self.duration_seconds),
        ]


def parse_history_record(record: Sequence[str]) -> HistoryRow:
    """Parse one CSV record of the run history. Raises ValueError if malformed."""
    if len(record) != len(HISTORY_COLUMNS):
        raise ValueError(f"expected {len(HISTORY_COLUMNS)} columns, found {len(record)}")
    started_at, command, result, exit_code, duration = (field.strip() for field in record)
    try:
        datetime.fromisoformat(started_at)
        date.fromisoformat(started_at[:10])
    except ValueError:
        raise ValueError(f"invalid started_at {started_at!r}") from None
    if command not in COMMAND_ORDER:
        raise ValueError(f"unknown command {command!r}")
    if result not in (RESULT_SUCCESS, RESULT_FAILURE):
        raise ValueError(f"invalid result {result!r}")
    try:
        exit_code_int = int(exit_code)
    except ValueError:
        raise ValueError(f"invalid exit_code {exit_code!r}") from None
    try:
        duration_int = int(duration)
    except ValueError:
        raise ValueError(f"invalid duration_seconds {duration!r}") from None
    if duration_int < 0:
        raise ValueError(f"invalid duration_seconds {duration!r}")
    return HistoryRow(started_at, command, result, exit_code_int, duration_int)


def parse_history(text: str) -> tuple[list[HistoryRow], list[tuple[int, str]]]:
    """Parse the run history CSV text.

    Returns the valid rows and a list of (line number, reason) for malformed rows,
    which are ignored. Blank lines and header rows are skipped.
    """
    rows: list[HistoryRow] = []
    errors: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = next(csv.reader([line]))
        except csv.Error as exc:
            errors.append((line_number, f"invalid CSV ({exc})"))
            continue
        if [field.strip() for field in record] == HISTORY_COLUMNS:
            continue
        try:
            rows.append(parse_history_record(record))
        except ValueError as exc:
            errors.append((line_number, str(exc)))
    return rows, errors


def last_success_dates(rows: Iterable[HistoryRow], today: date) -> dict[str, date]:
    """Return the date of the last successful run of each command.

    Rows dated after `today` are ignored: they come from a wrong device clock, and
    would otherwise keep the command from being due until that date.
    """
    result: dict[str, date] = {}
    for row in rows:
        if row.result != RESULT_SUCCESS or row.run_date > today:
            continue
        if row.command not in result or row.run_date > result[row.command]:
            result[row.command] = row.run_date
    return result


def format_history_line(row: HistoryRow) -> str:
    """Format a history row as a CSV line (without the line terminator)."""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="").writerow(row.as_record())
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# Command building (pure)
# --------------------------------------------------------------------------- #


def to_wsl_path(path: str) -> str:
    """Convert `C:\\Users\\x\\Docs` into `/mnt/./c/Users/x/Docs` (for rsync -R)."""
    drive, rest = path[0].lower(), path[2:]
    return "/mnt/./" + drive + rest.replace("\\", "/")


def build_ssh_command(port: int, key_path: str) -> str:
    """Build the remote shell string passed to rsync's `-e`."""
    # rsync splits -e on spaces but honours quotes, so quote a key path with spaces.
    key = f'"{key_path}"' if any(ch.isspace() for ch in key_path) else key_path
    return f"ssh -p {port} -i {key} -o BatchMode=yes"


def build_restic_backup_command(config: Mapping, is_windows: bool) -> list[str]:
    cmd = [
        "restic", "backup",
        "--repo", config["resticRepo"],
        "--skip-if-unchanged",
        "--group-by", "",
        "--password-file", config["resticPasswordFile"],
    ]
    if is_windows:
        cmd.append("--use-fs-snapshot")
    cmd += config["resticBackupExtraArgs"]
    cmd += config["backupPaths"]
    return cmd


def build_restic_forget_command(config: Mapping) -> list[str]:
    return [
        "restic", "forget", "--prune",
        "--repo", config["resticRepo"],
        "--group-by", "",
        "--password-file", config["resticPasswordFile"],
        *config["resticForgetArgs"],
    ]


def build_restic_check_command(config: Mapping) -> list[str]:
    return [
        "restic", "check",
        "--repo", config["resticRepo"],
        "--password-file", config["resticPasswordFile"],
        *config["resticCheckExtraArgs"],
    ]


def build_rsync_command(config: Mapping, is_windows: bool) -> list[str]:
    cmd = [
        "rsync", "-aR", "--delete", "--timeout=3600", "--stop-after=1380",
        "--info=stats2", "-hh",
        "-e", build_ssh_command(config["nasSSHPort"], config["sshKeyPath"]),
        *config["rsyncExtraArgs"],
    ]
    if is_windows:
        cmd += [to_wsl_path(path) for path in config["backupPaths"]]
    else:
        cmd += config["backupPaths"]
    cmd.append(f"{config['nasUser']}@{config['nasHost']}:{config['rsyncTargetFolder']}")
    if is_windows:
        cmd = ["wsl", "--exec", *cmd]
    return cmd


def build_command(command: str, config: Mapping, is_windows: bool) -> list[str]:
    if command == RESTIC_BACKUP:
        return build_restic_backup_command(config, is_windows)
    if command == RESTIC_FORGET:
        return build_restic_forget_command(config)
    if command == RESTIC_CHECK:
        return build_restic_check_command(config)
    if command == RSYNC:
        return build_rsync_command(config, is_windows)
    raise ValueError(f"unknown command {command!r}")


def format_command_line(cmd: Sequence[str]) -> str:
    """Render a command list for the logs (empty args show as '', URL passwords masked)."""
    return shlex.join(mask_url_password(arg) for arg in cmd)


def command_env(
    command: str,
    base_env: Mapping[str, str],
    restic_env: Mapping[str, str] | None,
    is_windows: bool,
) -> dict[str, str] | None:
    """Return the environment for a command, or None to inherit the current one."""
    if command in RESTIC_COMMANDS and restic_env:
        return {**base_env, **restic_env}
    if command == RSYNC and is_windows:
        # Without this, the messages of wsl.exe itself are UTF-16 instead of UTF-8.
        return {**base_env, "WSL_UTF8": "1"}
    return None


# --------------------------------------------------------------------------- #
# Logs and monitoring helpers (pure)
# --------------------------------------------------------------------------- #


def log_filename(started: datetime, success: bool, commands: Sequence[str]) -> str:
    """Final log filename: `timestamp_result[_commands].log`."""
    parts = [
        started.strftime(LOG_FILE_TIMESTAMP_FORMAT),
        RESULT_SUCCESS if success else RESULT_FAILURE,
        *(command.replace("-", "") for command in commands),
    ]
    return "_".join(parts) + ".log"


def running_log_filename(started: datetime) -> str:
    return f"{started.strftime(LOG_FILE_TIMESTAMP_FORMAT)}_RUNNING.log"


def mask_secret(text: str, secret: str | None) -> str:
    """Replace every occurrence of `secret` in `text` with a mask."""
    return text.replace(secret, SECRET_MASK) if secret else text


def mask_url_password(text: str) -> str:
    """Mask the password of `scheme://user:password@host` URLs."""
    return URL_PASSWORD_RE.sub(rf"\g<1>{SECRET_MASK}@", text)


def ping_url(base_url: str, ping_key: str, slug: str, suffix: str) -> str:
    return f"{base_url.rstrip('/')}/{ping_key}/{slug}/{suffix}"


def exit_status_suffix(exit_code: int) -> str:
    """Healthchecks only accepts exit codes 0-255; anything else is sent as `fail`."""
    return str(exit_code) if 0 <= exit_code <= 255 else "fail"


def tail_bytes(data: bytes, max_bytes: int) -> bytes:
    """Return the last `max_bytes` of `data`, without a broken UTF-8 char at the start."""
    if len(data) <= max_bytes:
        return data
    return data[-max_bytes:].decode("utf-8", errors="ignore").encode("utf-8")


def format_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


class OutputTail:
    """Keep (at least) the last `max_bytes` of a command's output in memory."""

    def __init__(self, max_bytes: int = PING_BODY_MAX_BYTES):
        self.max_bytes = max_bytes
        self._chunks: collections.deque[bytes] = collections.deque()
        self._size = 0

    def append_line(self, line: str) -> None:
        chunk = (line + "\n").encode("utf-8")
        self._chunks.append(chunk)
        self._size += len(chunk)
        while len(self._chunks) > 1 and self._size - len(self._chunks[0]) >= self.max_bytes:
            self._size -= len(self._chunks.popleft())

    def get(self) -> bytes:
        return tail_bytes(b"".join(self._chunks), self.max_bytes)


# --------------------------------------------------------------------------- #
# Execution plan (group failure rules)
# --------------------------------------------------------------------------- #

STATUS_SUCCESS = "success"
STATUS_FAILURE = "failure"
STATUS_SKIPPED = "skipped"


@dataclass(frozen=True)
class CommandOutcome:
    command: str
    status: str
    exit_code: int | None = None


def execute_plan(
    commands: Sequence[str],
    run_command: Callable[[str], int],
    on_skip: Callable[[str], None] | None = None,
) -> list[CommandOutcome]:
    """Run the commands in order. After a failure, skip the rest of that command's group.

    `run_command(slug)` runs one command and returns its exit code (0 = success).
    """
    failed_groups: set[str] = set()
    outcomes: list[CommandOutcome] = []
    for command in sorted(commands, key=COMMAND_ORDER.index):
        group = COMMAND_GROUPS[command]
        if group in failed_groups:
            if on_skip:
                on_skip(command)
            outcomes.append(CommandOutcome(command, STATUS_SKIPPED))
            continue
        exit_code = run_command(command)
        if exit_code == 0:
            outcomes.append(CommandOutcome(command, STATUS_SUCCESS, exit_code))
        else:
            failed_groups.add(group)
            outcomes.append(CommandOutcome(command, STATUS_FAILURE, exit_code))
    return outcomes


# --------------------------------------------------------------------------- #
# Logging setup
# --------------------------------------------------------------------------- #


class BackupFormatter(logging.Formatter):
    """Standard format, except command output lines, which are logged without prefix."""

    def __init__(self) -> None:
        super().__init__(LOG_FORMAT, LOG_DATE_FORMAT)

    def format(self, record: logging.LogRecord) -> str:
        if getattr(record, "raw", False):
            return record.getMessage()
        return super().format(record)


class ColorFormatter(BackupFormatter):
    COLORS = {
        SUCCESS: colorama.Fore.GREEN,
        logging.WARNING: colorama.Fore.YELLOW,
        logging.ERROR: colorama.Fore.RED,
        logging.CRITICAL: colorama.Fore.RED,
    }

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        color = None if getattr(record, "raw", False) else self.COLORS.get(record.levelno)
        return f"{color}{text}{colorama.Style.RESET_ALL}" if color else text


class LogFileHandler(logging.Handler):
    """Keep log lines in memory until a log file is opened, then write them live."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(BackupFormatter())
        self.lines: list[str] = []
        self.file: io.TextIOBase | None = None
        self.path: Path | None = None

    @property
    def is_open(self) -> bool:
        return self.file is not None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            if self.file is not None:
                self.file.write(line + "\n")
                self.file.flush()
            else:
                self.lines.append(line)
        except Exception:
            self.handleError(record)

    def open(self, path: Path) -> None:
        """Create the file with the lines kept so far; later lines are written live."""
        self.acquire()
        try:
            handle = open(path, "w", encoding="utf-8")
            handle.writelines(line + "\n" for line in self.lines)
            handle.flush()
            self.lines.clear()
            self.file, self.path = handle, path
        finally:
            self.release()

    def save(self, final_path: Path) -> None:
        """Close the open file and rename it, or write the kept lines to `final_path`."""
        self.acquire()
        try:
            if self.file is not None:
                self.file.close()
                self.file = None
                os.replace(self.path, final_path)
            else:
                with open(final_path, "w", encoding="utf-8") as handle:
                    handle.writelines(line + "\n" for line in self.lines)
                self.lines.clear()
            self.path = final_path
        finally:
            self.release()


def setup_logging() -> LogFileHandler:
    colorama.just_fix_windows_console()
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    for handler in list(LOG.handlers):
        LOG.removeHandler(handler)
    LOG.setLevel(logging.INFO)
    LOG.propagate = False

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(ColorFormatter() if sys.stdout.isatty() else BackupFormatter())
    LOG.addHandler(console)

    file_handler = LogFileHandler()
    LOG.addHandler(file_handler)
    return file_handler


def log_success(message: str) -> None:
    LOG.log(SUCCESS, message)


def log_output_line(line: str) -> None:
    LOG.info("%s", line, extra={"raw": True})


# --------------------------------------------------------------------------- #
# Side effects: files, processes, network, OS
# --------------------------------------------------------------------------- #


def resolve_config_path(config_file: str | None) -> Path:
    if config_file:
        path = Path(os.path.expanduser(config_file))
        if not path.is_file():
            raise ConfigError(f"config file {str(path)!r} (from --config-file) does not exist")
        return path
    path = SCRIPT_DIR / DEFAULT_CONFIG_FILE
    if not path.is_file():
        raise ConfigError(
            f"config file {str(path)!r} does not exist (create it from config.example.yaml "
            "or pass --config-file)"
        )
    return path


def load_yaml_file(path: Path) -> object:
    try:
        with open(path, encoding="utf-8") as handle:
            return yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file {str(path)!r} is not valid YAML: {exc}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"config file {str(path)!r} could not be read: {exc}") from None


def expand_home(config: Mapping) -> dict:
    """Expand a leading `~` in the local paths that are passed to the commands.

    `sshKeyPath` is left as is: ssh expands it, inside WSL on Windows.
    """
    expanded = dict(config)
    if config["resticPasswordFile"]:
        expanded["resticPasswordFile"] = os.path.expanduser(config["resticPasswordFile"])
    expanded["backupPaths"] = [os.path.expanduser(path) for path in config["backupPaths"]]
    return expanded


def load_restic_env(path_value: str) -> dict[str, str]:
    path = Path(os.path.expanduser(path_value))
    if not path.is_file():
        raise ConfigError(f"field 'resticEnvFile': file {str(path)!r} does not exist")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"field 'resticEnvFile': file {str(path)!r} could not be read: {exc}") from None
    try:
        return parse_env_text(text)
    except ValueError as exc:
        raise ConfigError(f"field 'resticEnvFile': file {str(path)!r} has a {exc}") from None


def load_history(path: Path) -> tuple[list[HistoryRow], list[tuple[int, str]]]:
    """Read the run history file. A missing file means an empty history."""
    if not path.exists():
        return [], []
    with open(path, encoding="utf-8", errors="replace", newline="") as handle:
        return parse_history(handle.read())


def append_history_row(path: Path, row: HistoryRow) -> None:
    """Append a row to the run history, creating the file (with its header) if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not path.exists() or path.stat().st_size == 0
    with open(path, "a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        if needs_header:
            writer.writerow(HISTORY_COLUMNS)
        writer.writerow(row.as_record())


def is_windows_admin() -> bool:
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def acquire_lock(path: Path) -> filelock.BaseFileLock | None:
    """Acquire the single-instance lock, or return None if another instance holds it."""
    lock = filelock.FileLock(str(path), timeout=0)
    try:
        lock.acquire(timeout=0)
    except filelock.Timeout:
        return None
    return lock


def stop_process(proc: subprocess.Popen, is_windows: bool) -> None:
    """Stop a command, giving it time to clean up (e.g. restic removes its repo lock)."""
    if proc.poll() is not None:
        return
    LOG.info(
        f"Waiting up to {STOP_GRACE_SECONDS}s for the running command to stop "
        "(press Ctrl+C again to kill it)"
    )
    try:
        # On Windows, terminate() kills the process right away, so only wait: the
        # command shares the console, so it has received the Ctrl+C too.
        if not is_windows:
            proc.terminate()
        # communicate() also drains the output, so a full pipe cannot block the exit.
        proc.communicate(timeout=STOP_GRACE_SECONDS)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        LOG.warning("Killing the running command")
        proc.kill()
        proc.wait()
    except OSError:
        pass


def run_streaming(cmd: Sequence[str], env: Mapping[str, str] | None) -> tuple[int, bytes]:
    """Run a command, streaming its merged stdout/stderr live to the logs.

    Returns the exit code and the tail of the output. If the command cannot be
    started, returns exit code 127 and the reason.
    """
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=dict(env) if env is not None else None,
        )
    except OSError as exc:
        reason = f"could not be started: {exc}"
        return EXIT_CANNOT_START, reason.encode("utf-8")

    tail = OutputTail()
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            log_output_line(line)
            tail.append_line(line)
        return proc.wait(), tail.get()
    except BaseException:
        stop_process(proc, is_windows=os.name == "nt")
        raise
    finally:
        if proc.stdout is not None:
            proc.stdout.close()


class HealthchecksPinger:
    def __init__(self, base_url: str, ping_key: str, session: requests.Session | None = None):
        self.base_url = base_url
        self.ping_key = ping_key
        self.session = session or self._make_session()

    @staticmethod
    def _make_session() -> requests.Session:
        retry = Retry(
            total=PING_RETRIES,
            backoff_factor=1,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=None,  # retry POST too: pings are safe to repeat
            raise_on_status=True,
        )
        session = requests.Session()
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def url(self, slug: str, suffix: str) -> str:
        return ping_url(self.base_url, self.ping_key, slug, suffix)

    def masked_url(self, slug: str, suffix: str) -> str:
        return mask_secret(self.url(slug, suffix), self.ping_key)

    def _send(self, slug: str, suffix: str, body: bytes | None = None) -> None:
        LOG.info(f"Sending Healthchecks ping {self.masked_url(slug, suffix)}")
        try:
            response = self.session.post(self.url(slug, suffix), data=body, timeout=PING_TIMEOUT_SECONDS)
            if not response.ok:
                detail = response.text.strip()[:200]
                raise requests.HTTPError(f"HTTP {response.status_code} {detail}".strip())
        except requests.RequestException as exc:
            reason = mask_secret(str(exc), self.ping_key) or type(exc).__name__
            LOG.error(f"Healthchecks ping for {slug} failed: {reason}")

    def ping_start(self, slug: str) -> None:
        self._send(slug, "start")

    def ping_exit(self, slug: str, exit_code: int, output: bytes) -> None:
        self._send(slug, exit_status_suffix(exit_code), output)


# --------------------------------------------------------------------------- #
# Main flow
# --------------------------------------------------------------------------- #


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup.py",
        description="Back up a set of folders with restic and/or rsync.",
    )
    commands = parser.add_argument_group("commands (at least one is required; they always run in this order)")
    commands.add_argument("--restic-backup", action="store_true", help="run restic backup of the backupPaths")
    commands.add_argument("--restic-forget", action="store_true", help="run restic forget --prune with the retention policy")
    commands.add_argument("--restic-check", action="store_true", help="run restic check on the repo")
    commands.add_argument("--rsync", action="store_true", help="rsync the backupPaths to the NAS")
    options = parser.add_argument_group("options")
    options.add_argument("--config-file", metavar="PATH", help="config file path (default: config.yaml next to the script)")
    options.add_argument("--log-path", metavar="DIR", help="folder for the log files (default: logPath from the config, or logs/ next to the script)")
    options.add_argument("--monitor", action="store_true", help="send Healthchecks.io pings for every executed command")
    options.add_argument("--scheduled", action="store_true", help="only run the commands that are due according to the schedule config block")
    options.add_argument("--dry-run", action="store_true", help="show what would be done, without doing it")
    options.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def selected_commands(args: argparse.Namespace) -> list[str]:
    return [command for command in COMMAND_ORDER if getattr(args, command.replace("-", "_"))]


class BackupRun:
    """State and steps of one script execution."""

    def __init__(self, args: argparse.Namespace, log_file: LogFileHandler, is_windows: bool):
        self.args = args
        self.log_file = log_file
        self.is_windows = is_windows
        self.started = datetime.now()
        self.started_monotonic = time.monotonic()
        self.raw_config: object = None
        self.config: dict | None = None
        self.restic_env: dict[str, str] | None = None
        self.pinger: HealthchecksPinger | None = None
        self.lock: filelock.BaseFileLock | None = None
        self.logged_commands: list[str] = []  # commands for the log filename
        self.had_error = False
        self.log_file_failed = False

    # -- paths ------------------------------------------------------------ #

    def log_dir(self) -> Path:
        if self.args.log_path:
            return Path(os.path.expanduser(self.args.log_path))
        log_path = None
        if self.config is not None:
            log_path = self.config.get("logPath")
        elif isinstance(self.raw_config, Mapping):
            candidate = self.raw_config.get("logPath")
            log_path = candidate if isinstance(candidate, str) and candidate.strip() else None
        if log_path:
            return Path(os.path.expanduser(log_path))
        return SCRIPT_DIR / DEFAULT_LOG_DIR

    def history_path(self) -> Path:
        value = self.config.get("historyFile") if self.config else None
        return Path(os.path.expanduser(value)) if value else SCRIPT_DIR / DEFAULT_HISTORY_FILE

    # -- steps ------------------------------------------------------------ #

    def execute(self) -> int:
        args = self.args
        LOG.info(f"backup.py version {__version__}")
        if args.dry_run:
            LOG.info("Dry run: nothing will be executed")

        commands = selected_commands(args)
        if not commands:
            LOG.error(
                "No command provided: pass at least one of --restic-backup, "
                "--restic-forget, --restic-check or --rsync"
            )
            # Best effort, only so that log_dir() can use the logPath of the config.
            try:
                self.raw_config = load_yaml_file(resolve_config_path(args.config_file))
            except ConfigError:
                pass
            return EXIT_ERROR

        try:
            config_path = resolve_config_path(args.config_file)
            LOG.info(f"Loading config file {config_path}")
            self.raw_config = load_yaml_file(config_path)
            self.config = validate_config(self.raw_config, commands, args.monitor, self.is_windows)
            self.config = expand_home(self.config)
            if self.config["resticEnvFile"]:
                self.restic_env = load_restic_env(self.config["resticEnvFile"])
        except ConfigError as exc:
            for error in exc.errors:
                LOG.error(f"Invalid config: {error}")
            return EXIT_ERROR
        LOG.info("Config is valid")
        if self.restic_env is not None:
            names = ", ".join(sorted(self.restic_env)) or "none"
            LOG.info(f"Loaded restic environment variables: {names}")

        if args.dry_run:
            return self.dry_run(commands)

        self.lock = acquire_lock(SCRIPT_DIR / LOCK_FILE)
        if self.lock is None:
            LOG.warning("Another instance of the script is already running, exiting")
            return EXIT_OK

        if self.is_windows and RESTIC_BACKUP in commands and not is_windows_admin():
            LOG.error("--restic-backup requires admin rights on Windows (for --use-fs-snapshot)")
            return EXIT_ERROR

        planned = self.plan(commands)
        if not planned:
            LOG.info("No command is due, nothing to do")
            return EXIT_OK

        if args.monitor:
            self.pinger = HealthchecksPinger(
                self.config["healthchecksBaseUrl"], self.config["healthchecksPingKey"]
            )

        LOG.info(f"Commands to run: {', '.join(planned)}")
        outcomes = execute_plan(planned, self.run_command, self.on_skip)
        if any(outcome.status != STATUS_SUCCESS for outcome in outcomes) or self.had_error:
            return EXIT_ERROR
        return EXIT_OK

    def plan(self, commands: Sequence[str]) -> list[str]:
        """Return the commands to run, applying the schedule if --scheduled is passed."""
        if not self.args.scheduled:
            return list(commands)
        path = self.history_path()
        LOG.info(f"Reading run history {path}")
        try:
            rows, errors = load_history(path)
        except OSError as exc:
            LOG.error(f"Run history {path} could not be read ({exc}); treating it as empty")
            rows, errors = [], []
        for line_number, reason in errors:
            LOG.error(f"Ignoring malformed row in run history {path} at line {line_number}: {reason}")
        today = date.today()
        future_rows = sum(row.run_date > today for row in rows)
        if future_rows:
            LOG.warning(
                f"Ignoring {future_rows} row(s) dated in the future in run history {path} "
                "(was the device clock wrong?)"
            )
        last_success = last_success_dates(rows, today)
        due: list[str] = []
        for command in commands:
            decision = decide_due(command, self.config["schedule"], last_success, today)
            LOG.info(decision.message())
            if decision.due:
                due.append(command)
        return due

    def dry_run(self, commands: Sequence[str]) -> int:
        planned = self.plan(commands)
        if not planned:
            LOG.info("No command is due, nothing would be run")
            return EXIT_OK
        key = self.config.get("healthchecksPingKey")
        for command in planned:
            cmd = build_command(command, self.config, self.is_windows)
            LOG.info(f"[dry run] Would run {DISPLAY_NAMES[command]}: {format_command_line(cmd)}")
            if command in RESTIC_COMMANDS and self.restic_env:
                LOG.info(f"[dry run]   with restic environment variables: {', '.join(sorted(self.restic_env))}")
            if self.args.monitor:
                base = self.config["healthchecksBaseUrl"]
                start = mask_secret(ping_url(base, key, command, "start"), key)
                exit_ = mask_secret(ping_url(base, key, command, "<exitcode>"), key)
                LOG.info(f"[dry run]   with Healthchecks pings {start} and {exit_}")
        return EXIT_OK

    def ensure_log_file(self) -> None:
        """Create the RUNNING log file when the first command starts."""
        if self.log_file.is_open or self.log_file_failed:
            return
        log_dir = self.log_dir()
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            self.log_file.open(log_dir / running_log_filename(self.started))
        except OSError as exc:
            self.log_file_failed = True
            self.had_error = True
            LOG.error(f"Log file could not be created in {log_dir}: {exc}")

    def on_skip(self, command: str) -> None:
        self.logged_commands.append(command)
        LOG.warning(
            f"Skipping {DISPLAY_NAMES[command]} because a previous "
            f"{COMMAND_GROUPS[command]} command failed"
        )

    def run_command(self, command: str) -> int:
        self.ensure_log_file()
        self.logged_commands.append(command)
        name = DISPLAY_NAMES[command]
        cmd = build_command(command, self.config, self.is_windows)
        env = command_env(command, os.environ, self.restic_env, self.is_windows)

        if self.pinger:
            self.pinger.ping_start(command)
        LOG.info(f"Starting {name}: {format_command_line(cmd)}")
        started_at = datetime.now().astimezone()
        started_monotonic = time.monotonic()
        exit_code, output = run_streaming(cmd, env)
        duration = time.monotonic() - started_monotonic

        if exit_code == EXIT_CANNOT_START:
            LOG.error(f"{name} {output.decode('utf-8', errors='replace')}")
        if exit_code == 0:
            log_success(f"{name} finished successfully in {format_duration(duration)}")
        else:
            LOG.error(f"{name} failed with exit code {exit_code} after {format_duration(duration)}")

        row = HistoryRow(
            started_at=started_at.isoformat(timespec="seconds"),
            command=command,
            result=RESULT_SUCCESS if exit_code == 0 else RESULT_FAILURE,
            exit_code=exit_code,
            duration_seconds=int(round(duration)),
        )
        history = self.history_path()
        try:
            append_history_row(history, row)
        except OSError as exc:
            self.had_error = True
            LOG.error(f"Could not write to run history {history}: {exc}")

        if self.pinger:
            self.pinger.ping_exit(command, exit_code, output)
        return exit_code

    # -- end -------------------------------------------------------------- #

    def finish(self, exit_code: int) -> None:
        LOG.info(f"Total duration: {format_duration(time.monotonic() - self.started_monotonic)}")
        needs_file = not self.args.dry_run and (self.log_file.is_open or exit_code != EXIT_OK)
        if needs_file:
            log_dir = self.log_file.path.parent if self.log_file.is_open else self.log_dir()
            final = log_dir / log_filename(self.started, exit_code == EXIT_OK, self.logged_commands)
            LOG.info(f"Log file saved to {final}")
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                self.log_file.save(final)
            except OSError as exc:
                LOG.error(f"Log file could not be saved to {final}: {exc}")
        if self.lock is not None:
            try:
                self.lock.release()
            except Exception:
                pass


def _raise_keyboard_interrupt(signum, frame):  # pragma: no cover - signal handler
    raise KeyboardInterrupt


def main(argv: Sequence[str] | None = None) -> int:
    log_file = setup_logging()
    args = build_arg_parser().parse_args(argv)  # exits with 0 (--help/--version) or 2
    if hasattr(signal, "SIGTERM") and os.name != "nt":
        signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)

    run = BackupRun(args, log_file, is_windows=os.name == "nt")
    try:
        exit_code = run.execute()
    except KeyboardInterrupt:
        LOG.error("Interrupted: stopping the running command and exiting")
        exit_code = EXIT_ERROR
    except Exception:
        LOG.exception("Unexpected error")
        exit_code = EXIT_ERROR
    try:
        run.finish(exit_code)
    except KeyboardInterrupt:
        pass
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
