"""Unit tests for backup.py: the pure logic, and the main flow with fake commands."""

import signal
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest
import yaml

import backup
from backup import (
    RESTIC_BACKUP,
    RESTIC_CHECK,
    RESTIC_FORGET,
    RSYNC,
    ConfigError,
)

EXAMPLE_CONFIG = Path(backup.__file__).with_name("config.example.yaml")


def minimal_config(**overrides):
    raw = {"version": "1", "backupPaths": ["C:\\Users\\x\\Docs"]}
    raw.update(overrides)
    return raw


def full_config(**overrides):
    raw = minimal_config(
        resticRepo="s3:https://example.com/bucket",
        resticPasswordFile="C:\\secrets\\pass.txt",
        nasHost="192.168.1.100",
        nasUser="me",
        sshKeyPath="~/.ssh/key",
        rsyncTargetFolder="/backup/",
        healthchecksPingKey="secret-key",
    )
    raw.update(overrides)
    return raw


def errors_of(raw, commands=(), monitor=False, is_windows=True):
    with pytest.raises(ConfigError) as info:
        backup.validate_config(raw, commands, monitor, is_windows)
    return info.value.errors


# --------------------------------------------------------------------------- #
# Intervals and date arithmetic
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "interval, expected",
    [("1d", (1, "d")), ("2w", (2, "w")), ("3m", (3, "m")), ("10y", (10, "y"))],
)
def test_parse_interval_valid(interval, expected):
    assert backup.parse_interval(interval) == expected


@pytest.mark.parametrize("interval", ["0d", "01d", "1", "d", "1h", "1D", "-1d", " 1d", "1d ", "", 1, None])
def test_parse_interval_invalid(interval):
    with pytest.raises(ValueError):
        backup.parse_interval(interval)


@pytest.mark.parametrize(
    "start, interval, expected",
    [
        (date(2026, 11, 7), "1d", date(2026, 11, 8)),
        (date(2026, 12, 31), "1d", date(2027, 1, 1)),
        (date(2026, 11, 7), "2w", date(2026, 11, 21)),
        (date(2026, 10, 20), "1m", date(2026, 11, 20)),
        (date(2026, 1, 31), "1m", date(2026, 2, 28)),
        (date(2028, 1, 31), "1m", date(2028, 2, 29)),  # leap year
        (date(2026, 3, 31), "1m", date(2026, 4, 30)),
        (date(2026, 11, 30), "3m", date(2027, 2, 28)),
        (date(2026, 12, 15), "1m", date(2027, 1, 15)),
        (date(2026, 5, 10), "14m", date(2027, 7, 10)),
        (date(2028, 2, 29), "1y", date(2029, 2, 28)),
        (date(2028, 2, 29), "4y", date(2032, 2, 29)),
        (date(2026, 6, 1), "2y", date(2028, 6, 1)),
    ],
)
def test_add_interval(start, interval, expected):
    assert backup.add_interval(start, interval) == expected


def test_add_interval_saturates_on_overflow():
    assert backup.add_interval(date(2026, 1, 1), "99999y") == date.max
    assert backup.add_interval(date(2026, 1, 1), "99999999d") == date.max


# --------------------------------------------------------------------------- #
# Due / not due
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("command", backup.COMMAND_ORDER)
def test_due_without_interval(command):
    decision = backup.decide_due(command, {}, {command: date(2026, 11, 7)}, date(2026, 11, 7))
    assert decision.due
    assert decision.message() == f"{command} due (no interval configured)"


@pytest.mark.parametrize("command", backup.COMMAND_ORDER)
def test_due_without_previous_success(command):
    schedule = {backup.SCHEDULE_KEYS[command]: "1d"}
    decision = backup.decide_due(command, schedule, {}, date(2026, 11, 7))
    assert decision.due
    assert decision.message() == f"{command} due (no previous successful run)"


@pytest.mark.parametrize("command", backup.COMMAND_ORDER)
def test_due_when_interval_elapsed(command):
    schedule = {backup.SCHEDULE_KEYS[command]: "1d"}
    decision = backup.decide_due(command, schedule, {command: date(2026, 11, 6)}, date(2026, 11, 7))
    assert decision.due
    assert decision.message() == f"{command} due (last success 2026-11-06)"


@pytest.mark.parametrize("command", backup.COMMAND_ORDER)
def test_not_due(command):
    schedule = {backup.SCHEDULE_KEYS[command]: "1m"}
    decision = backup.decide_due(command, schedule, {command: date(2026, 10, 20)}, date(2026, 11, 7))
    assert not decision.due
    assert decision.next_due == date(2026, 11, 20)
    assert decision.message() == f"{command} not due (last success 2026-10-20, next due 2026-11-20)"


def test_due_on_exact_next_due_date():
    schedule = {"resticCheck": "1m"}
    last = {RESTIC_CHECK: date(2026, 10, 20)}
    assert not backup.decide_due(RESTIC_CHECK, schedule, last, date(2026, 11, 19)).due
    assert backup.decide_due(RESTIC_CHECK, schedule, last, date(2026, 11, 20)).due


def test_same_day_success_is_not_due_again():
    schedule = {"resticBackup": "1d"}
    last = {RESTIC_BACKUP: date(2026, 11, 7)}
    assert not backup.decide_due(RESTIC_BACKUP, schedule, last, date(2026, 11, 7)).due


def test_schedule_of_other_command_does_not_apply():
    schedule = {"rsync": "1w"}
    decision = backup.decide_due(RESTIC_BACKUP, schedule, {RESTIC_BACKUP: date(2026, 11, 7)}, date(2026, 11, 7))
    assert decision.reason == "no-interval"


# --------------------------------------------------------------------------- #
# Run history
# --------------------------------------------------------------------------- #

HISTORY_TEXT = """started_at,command,result,exit_code,duration_seconds
2026-11-07T20:00:03+01:00,restic-backup,SUCCESS,0,412
2026-11-07T20:06:55+01:00,restic-forget,SUCCESS,0,95
2026-11-07T20:08:30+01:00,rsync,FAILURE,23,1804
"""


def test_parse_history_valid():
    rows, errors = backup.parse_history(HISTORY_TEXT)
    assert errors == []
    assert len(rows) == 3
    assert rows[0] == backup.HistoryRow("2026-11-07T20:00:03+01:00", RESTIC_BACKUP, "SUCCESS", 0, 412)
    assert rows[2].exit_code == 23


def test_parse_history_malformed_rows_are_reported_and_ignored():
    text = (
        "started_at,command,result,exit_code,duration_seconds\n"
        "2026-11-07T20:00:03+01:00,restic-backup,SUCCESS,0,412\n"
        "garbage\n"
        "2026-13-07T20:00:03+01:00,rsync,SUCCESS,0,1\n"
        "2026-11-07T20:00:03+01:00,unknown,SUCCESS,0,1\n"
        "2026-11-07T20:00:03+01:00,rsync,MAYBE,0,1\n"
        "2026-11-07T20:00:03+01:00,rsync,SUCCESS,x,1\n"
        "2026-11-07T20:00:03+01:00,rsync,SUCCESS,0,-5\n"
        "\n"
        "2026-11-08T20:00:03+01:00,rsync,SUCCESS,0,10\n"
    )
    rows, errors = backup.parse_history(text)
    assert [row.command for row in rows] == [RESTIC_BACKUP, RSYNC]
    assert [line for line, _ in errors] == [3, 4, 5, 6, 7, 8]


def test_parse_history_empty_text():
    assert backup.parse_history("") == ([], [])


def test_history_run_date_ignores_offset():
    row = backup.HistoryRow("2026-11-07T23:30:00-05:00", RSYNC, "SUCCESS", 0, 1)
    assert row.run_date == date(2026, 11, 7)


def test_last_success_dates_only_counts_successes():
    rows, _ = backup.parse_history(
        HISTORY_TEXT
        + "2026-11-09T20:00:00+01:00,restic-backup,FAILURE,3,10\n"
        + "2026-11-05T20:00:00+01:00,restic-backup,SUCCESS,0,10\n"
    )
    last = backup.last_success_dates(rows, date(2026, 11, 10))
    assert last == {RESTIC_BACKUP: date(2026, 11, 7), RESTIC_FORGET: date(2026, 11, 7)}


def test_last_success_dates_ignores_future_rows():
    rows, _ = backup.parse_history(HISTORY_TEXT + "2030-01-01T20:00:00+01:00,restic-backup,SUCCESS,0,10\n")
    assert backup.last_success_dates(rows, date(2026, 11, 7))[RESTIC_BACKUP] == date(2026, 11, 7)
    assert RESTIC_BACKUP not in backup.last_success_dates(rows, date(2026, 11, 6))


def test_load_history_missing_file(tmp_path):
    assert backup.load_history(tmp_path / "missing.csv") == ([], [])


def test_history_roundtrip(tmp_path):
    path = tmp_path / "sub" / "history.csv"
    row = backup.HistoryRow("2026-11-07T20:00:03+01:00", RSYNC, "FAILURE", 23, 1804)
    backup.append_history_row(path, row)
    backup.append_history_row(path, row)
    text = path.read_text(encoding="utf-8")
    assert text.splitlines()[0] == ",".join(backup.HISTORY_COLUMNS)
    assert text.count("started_at") == 1
    rows, errors = backup.load_history(path)
    assert rows == [row, row] and errors == []


def test_format_history_line():
    row = backup.HistoryRow("2026-11-07T20:00:03+01:00", RESTIC_BACKUP, "SUCCESS", 0, 412)
    assert backup.format_history_line(row) == "2026-11-07T20:00:03+01:00,restic-backup,SUCCESS,0,412"


# --------------------------------------------------------------------------- #
# Config validation
# --------------------------------------------------------------------------- #


def test_example_config_is_valid():
    raw = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    config = backup.validate_config(raw, backup.COMMAND_ORDER, True, is_windows=True)
    assert config["backupPaths"][0] == "C:\\Users\\example\\Desktop"
    assert config["nasSSHPort"] == 22


def test_minimal_config_defaults():
    config = backup.validate_config(minimal_config(), [], False, is_windows=True)
    assert config["resticForgetArgs"] == ["--keep-daily=7", "--keep-weekly=8", "--keep-monthly=12"]
    assert config["resticBackupExtraArgs"] == []
    assert config["resticCheckExtraArgs"] == []
    assert config["rsyncExtraArgs"] == []
    assert config["nasSSHPort"] == 22
    assert config["healthchecksBaseUrl"] == "https://hc-ping.com"
    assert config["schedule"] == {}
    assert config["logPath"] is None
    assert config["historyFile"] is None
    assert config["resticEnvFile"] is None


def test_restic_forget_args_replace_default():
    config = backup.validate_config(minimal_config(resticForgetArgs=["--keep-last=3"]), [], False, True)
    assert config["resticForgetArgs"] == ["--keep-last=3"]


def test_version_missing():
    raw = minimal_config()
    del raw["version"]
    [error] = errors_of(raw)
    assert "version" in error and '"1"' in error


@pytest.mark.parametrize("version", ["2", 1, 1.0, None])
def test_version_unsupported_is_reported_alone(version):
    # version is checked before anything else: other problems are not reported
    raw = {"version": version, "unknownKey": 1}
    [error] = errors_of(raw)
    assert "version" in error and backup.describe_value(version) in error and '"1"' in error


def test_config_must_be_mapping():
    [error] = errors_of(["a", "b"])
    assert "mapping" in error


@pytest.mark.parametrize(
    "commands, monitor, missing",
    [
        ([RESTIC_BACKUP], False, {"resticRepo", "resticPasswordFile"}),
        ([RESTIC_FORGET], False, {"resticRepo", "resticPasswordFile"}),
        ([RESTIC_CHECK], False, {"resticRepo", "resticPasswordFile"}),
        ([RSYNC], False, {"nasHost", "nasUser", "sshKeyPath", "rsyncTargetFolder"}),
        ([], True, {"healthchecksPingKey"}),
    ],
)
def test_required_fields_per_command(commands, monitor, missing):
    errors = errors_of(minimal_config(), commands, monitor)
    reported = {name for name in backup.KNOWN_FIELDS for e in errors if f"'{name}' is missing" in e}
    assert reported == missing


def test_required_fields_present_ok():
    backup.validate_config(full_config(), backup.COMMAND_ORDER, True, is_windows=True)


def test_command_fields_not_required_without_command():
    config = backup.validate_config(minimal_config(), [], False, True)
    assert config["resticRepo"] is None and config["nasHost"] is None


def test_backup_paths_missing():
    raw = minimal_config()
    del raw["backupPaths"]
    assert any("'backupPaths' is missing" in e for e in errors_of(raw))


@pytest.mark.parametrize("value", [[], "C:\\x", None, {"a": 1}])
def test_backup_paths_wrong_type(value):
    assert any("backupPaths" in e for e in errors_of(minimal_config(backupPaths=value)))


def test_backup_paths_item_wrong_type():
    errors = errors_of(minimal_config(backupPaths=["C:\\x", 3]))
    assert any("item 1" in e for e in errors)


@pytest.mark.parametrize(
    "path",
    ["\\\\server\\share\\x", "//server/share", "relative\\path", "C:relative", "\\Users\\x", "/home/x"],
)
def test_windows_backup_paths_rejected(path):
    errors = errors_of(minimal_config(backupPaths=[path]), is_windows=True)
    assert len(errors) == 1 and repr(path) in errors[0]


@pytest.mark.parametrize("path", ["C:\\Users\\x", "d:\\", "E:/data"])
def test_windows_backup_paths_accepted(path):
    backup.validate_config(minimal_config(backupPaths=[path]), [], False, is_windows=True)


def test_linux_backup_paths_not_checked_for_drive_letter():
    backup.validate_config(minimal_config(backupPaths=["/home/x", "relative"]), [], False, is_windows=False)


def test_unknown_top_level_key():
    errors = errors_of(minimal_config(backupPath=["x"]))
    assert errors == ["unknown field 'backupPath'"]


@pytest.mark.parametrize("name", backup.STRING_FIELDS)
@pytest.mark.parametrize("value", [123, None, "", ["x"], True])
def test_string_fields_wrong_type(name, value):
    errors = errors_of(minimal_config(**{name: value}))
    assert any(name in e and "string" in e for e in errors)


@pytest.mark.parametrize("name", backup.STRING_LIST_FIELDS)
@pytest.mark.parametrize("value", ["--verbose", None, ["--ok", 5]])
def test_list_fields_wrong_type(name, value):
    errors = errors_of(minimal_config(**{name: value}))
    assert any(name in e for e in errors)


@pytest.mark.parametrize("port", [0, 65536, -1, "22", True, 22.0, None])
def test_ssh_port_invalid(port):
    errors = errors_of(minimal_config(nasSSHPort=port))
    assert any("nasSSHPort" in e for e in errors)


@pytest.mark.parametrize("port", [1, 22, 2222, 65535])
def test_ssh_port_valid(port):
    assert backup.validate_config(minimal_config(nasSSHPort=port), [], False, True)["nasSSHPort"] == port


def test_healthchecks_base_url_must_be_http():
    errors = errors_of(minimal_config(healthchecksBaseUrl="hc-ping.com"))
    assert any("healthchecksBaseUrl" in e for e in errors)


def test_schedule_valid():
    schedule = {"resticBackup": "1d", "resticForget": "1w", "resticCheck": "1m", "rsync": "2y"}
    config = backup.validate_config(minimal_config(schedule=schedule), [], False, True)
    assert config["schedule"] == schedule


def test_schedule_unknown_key():
    errors = errors_of(minimal_config(schedule={"resticbackup": "1d"}))
    assert len(errors) == 1 and "'resticbackup'" in errors[0] and "schedule" in errors[0]


@pytest.mark.parametrize("value", ["1h", "0d", "d", 1, None, "1 d", "1M"])
def test_schedule_invalid_value(value):
    errors = errors_of(minimal_config(schedule={"rsync": value}))
    assert len(errors) == 1 and "schedule.rsync" in errors[0]


@pytest.mark.parametrize("value", [None, ["1d"], "1d"])
def test_schedule_must_be_mapping(value):
    errors = errors_of(minimal_config(schedule=value))
    assert any("'schedule' must be a mapping" in e for e in errors)


def test_schedule_validated_even_without_scheduled_or_commands():
    errors = errors_of(minimal_config(schedule={"rsync": "5x"}), commands=[])
    assert errors


def test_all_errors_reported_together():
    errors = errors_of(minimal_config(nasSSHPort=0, typo=1, schedule={"rsync": "1h"}), [RSYNC])
    assert len(errors) == 1 + 1 + 1 + 4


def test_example_yaml_windows_paths_unquoted():
    raw = yaml.safe_load('version: "1"\nbackupPaths:\n  - C:\\Users\\example\\Documents\n')
    assert raw["backupPaths"] == ["C:\\Users\\example\\Documents"]


# --------------------------------------------------------------------------- #
# Restic environment file
# --------------------------------------------------------------------------- #


def test_parse_env_text():
    text = "# comment\n\nAWS_ACCESS_KEY_ID=abc\nAWS_SECRET_ACCESS_KEY=x=y$HOME\n"
    assert backup.parse_env_text(text) == {"AWS_ACCESS_KEY_ID": "abc", "AWS_SECRET_ACCESS_KEY": "x=y$HOME"}


def test_parse_env_text_no_interpolation():
    assert backup.parse_env_text("A=1\nB=${A}\n") == {"A": "1", "B": "${A}"}


@pytest.mark.parametrize(
    "text, line",
    [("A=1\n\nNOEQUALS\n", 3), ("# c\nA=1\n  bad line here\n", 3), ("bad line\n", 1)],
)
def test_parse_env_text_malformed(text, line):
    with pytest.raises(ValueError, match=f"line {line}"):
        backup.parse_env_text(text)


def test_parse_env_error_does_not_leak_content():
    with pytest.raises(ValueError) as info:
        backup.parse_env_text("my secret value\n")
    assert "secret" not in str(info.value)


def test_load_restic_env_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="does not exist"):
        backup.load_restic_env(str(tmp_path / "missing.env"))


# --------------------------------------------------------------------------- #
# Command building
# --------------------------------------------------------------------------- #


def built(command, is_windows, **overrides):
    config = backup.validate_config(full_config(**overrides), backup.COMMAND_ORDER, False, is_windows)
    return backup.build_command(command, config, is_windows)


def test_restic_backup_windows():
    cmd = built(RESTIC_BACKUP, True, resticBackupExtraArgs=["--exclude=*.tmp"],
                backupPaths=["C:\\Users\\x\\Docs", "D:\\Photos"])
    assert cmd == [
        "restic", "backup", "--repo", "s3:https://example.com/bucket", "--skip-if-unchanged",
        "--group-by", "", "--password-file", "C:\\secrets\\pass.txt", "--use-fs-snapshot",
        "--exclude=*.tmp", "C:\\Users\\x\\Docs", "D:\\Photos",
    ]


def test_restic_backup_linux():
    cmd = built(RESTIC_BACKUP, False, backupPaths=["/home/x", "/data"], resticPasswordFile="/p")
    assert cmd == [
        "restic", "backup", "--repo", "s3:https://example.com/bucket", "--skip-if-unchanged",
        "--group-by", "", "--password-file", "/p", "/home/x", "/data",
    ]
    assert "''" not in cmd


def test_restic_forget_default_and_custom():
    assert built(RESTIC_FORGET, False, backupPaths=["/x"]) == [
        "restic", "forget", "--prune", "--repo", "s3:https://example.com/bucket", "--group-by", "",
        "--password-file", "C:\\secrets\\pass.txt", "--keep-daily=7", "--keep-weekly=8", "--keep-monthly=12",
    ]
    cmd = built(RESTIC_FORGET, True, resticForgetArgs=["--keep-last=2"])
    assert cmd[-1] == "--keep-last=2" and "--keep-daily=7" not in cmd


def test_restic_check():
    assert built(RESTIC_CHECK, True, resticCheckExtraArgs=["--verbose"]) == [
        "restic", "check", "--repo", "s3:https://example.com/bucket",
        "--password-file", "C:\\secrets\\pass.txt", "--verbose",
    ]


def test_rsync_linux():
    cmd = built(RSYNC, False, backupPaths=["/home/x/Docs", "/data/my photos"], nasSSHPort=2222,
                rsyncExtraArgs=["--compress"])
    assert cmd == [
        "rsync", "-aR", "--delete", "--timeout=3600", "--stop-after=1380", "--info=stats2", "-hh",
        "-e", "ssh -p 2222 -i ~/.ssh/key -o BatchMode=yes", "--compress",
        "/home/x/Docs", "/data/my photos", "me@192.168.1.100:/backup/",
    ]


def test_rsync_windows_uses_wsl_and_converts_paths():
    cmd = built(RSYNC, True, backupPaths=["C:\\Users\\x\\My Docs", "d:\\Photos"])
    assert cmd[:3] == ["wsl", "--exec", "rsync"]
    assert cmd[-3:] == ["/mnt/./c/Users/x/My Docs", "/mnt/./d/Photos", "me@192.168.1.100:/backup/"]
    assert "-e" in cmd and cmd[cmd.index("-e") + 1] == "ssh -p 22 -i ~/.ssh/key -o BatchMode=yes"


@pytest.mark.parametrize(
    "path, expected",
    [
        ("C:\\Users\\x\\Docs", "/mnt/./c/Users/x/Docs"),
        ("D:\\", "/mnt/./d/"),
        ("e:/data/x", "/mnt/./e/data/x"),
        ("C:\\a b\\c&d", "/mnt/./c/a b/c&d"),
    ],
)
def test_to_wsl_path(path, expected):
    assert backup.to_wsl_path(path) == expected


def test_ssh_command_quotes_key_with_spaces():
    assert backup.build_ssh_command(22, "/home/me/my key") == 'ssh -p 22 -i "/home/me/my key" -o BatchMode=yes'


def test_format_command_line_shows_empty_arg():
    assert backup.format_command_line(["restic", "--group-by", ""]) == "restic --group-by ''"


@pytest.mark.parametrize(
    "arg, expected",
    [
        ("rest:https://me:s3cret@host:8000/r", "rest:https://me:****@host:8000/r"),
        ("rest:https://me:p@ss@host/", "rest:https://me:****@host/"),
        ("s3:https://s3.region.backblazeb2.com/bucket", "s3:https://s3.region.backblazeb2.com/bucket"),
        ("rest:http://host:8000/a@b", "rest:http://host:8000/a@b"),
        ("sftp://me@host:22//repo", "sftp://me@host:22//repo"),
        ("me@192.168.1.100:/backup/", "me@192.168.1.100:/backup/"),
    ],
)
def test_url_password_is_masked_in_command_lines(arg, expected):
    assert backup.mask_url_password(arg) == expected
    assert backup.format_command_line(["restic", arg]) == backup.shlex.join(["restic", expected])


def test_expand_home(monkeypatch):
    monkeypatch.setattr(backup.os.path, "expanduser", lambda path: path.replace("~", "/home/me", 1))
    raw = full_config(backupPaths=["~/docs", "/data"], resticPasswordFile="~/pass", sshKeyPath="~/.ssh/key")
    config = backup.expand_home(backup.validate_config(raw, [], False, is_windows=False))
    assert config["backupPaths"] == ["/home/me/docs", "/data"]
    assert config["resticPasswordFile"] == "/home/me/pass"
    assert config["sshKeyPath"] == "~/.ssh/key"


def test_expand_home_without_password_file():
    config = backup.validate_config(minimal_config(), [], False, True)
    assert backup.expand_home(config) == config


def test_command_env():
    base, restic_env = {"PATH": "p", "A": "old"}, {"A": "new"}
    assert backup.command_env(RESTIC_BACKUP, base, restic_env, True) == {"PATH": "p", "A": "new"}
    assert backup.command_env(RESTIC_BACKUP, base, None, True) is None
    # the restic variables are never passed to rsync
    assert backup.command_env(RSYNC, base, restic_env, True) == {"PATH": "p", "A": "old", "WSL_UTF8": "1"}
    assert backup.command_env(RSYNC, base, restic_env, False) is None


# --------------------------------------------------------------------------- #
# Log filenames, masking and pings
# --------------------------------------------------------------------------- #

START = datetime(2026, 11, 7, 20, 0, 0)


def test_log_filename():
    assert backup.log_filename(START, True, [RESTIC_BACKUP, RSYNC]) == "2026-11-07_20-00-00_SUCCESS_resticbackup_rsync.log"
    assert backup.log_filename(START, False, [RESTIC_FORGET]) == "2026-11-07_20-00-00_FAILURE_resticforget.log"


def test_log_filename_without_commands():
    assert backup.log_filename(START, False, []) == "2026-11-07_20-00-00_FAILURE.log"


def test_running_log_filename():
    assert backup.running_log_filename(START) == "2026-11-07_20-00-00_RUNNING.log"


def test_mask_secret():
    url = backup.ping_url("https://hc-ping.com", "abc123", "rsync", "start")
    assert url == "https://hc-ping.com/abc123/rsync/start"
    assert backup.mask_secret(url, "abc123") == "https://hc-ping.com/****/rsync/start"
    assert backup.mask_secret("nothing here", "abc123") == "nothing here"
    assert backup.mask_secret("text", None) == "text"


def test_ping_url_strips_trailing_slash():
    assert backup.ping_url("https://hc.example.com/ping/", "k", "restic-check", "0") == "https://hc.example.com/ping/k/restic-check/0"


@pytest.mark.parametrize("code, suffix", [(0, "0"), (3, "3"), (127, "127"), (255, "255"), (256, "fail"), (-9, "fail"), (3221225786, "fail")])
def test_exit_status_suffix(code, suffix):
    assert backup.exit_status_suffix(code) == suffix


def test_output_tail_keeps_last_bytes():
    tail = backup.OutputTail(max_bytes=10)
    for i in range(100):
        tail.append_line(f"line{i}")
    data = tail.get()
    assert len(data) == 10
    assert data.endswith(b"line99\n")


def test_tail_bytes_does_not_break_utf8():
    data = "aé".encode("utf-8")  # 3 bytes, é is 2
    assert backup.tail_bytes(data, 1).decode("utf-8") == ""
    assert backup.tail_bytes(data, 2) == "é".encode("utf-8")
    assert backup.tail_bytes(data, 10) == data


class FakeResponse:
    def __init__(self, status):
        self.status_code = status
        self.ok = 200 <= status < 300
        self.text = "not found" if status == 404 else "OK"


class FakeSession:
    def __init__(self, status=200, exc=None):
        self.status, self.exc, self.calls = status, exc, []

    def post(self, url, data=None, timeout=None):
        self.calls.append((url, data, timeout))
        if self.exc:
            raise self.exc
        return FakeResponse(self.status)


def test_pinger_sends_start_and_exit(caplog):
    session = FakeSession()
    pinger = backup.HealthchecksPinger("https://hc-ping.com", "KEY123", session)
    with caplog.at_level("INFO", logger="backup"):
        pinger.ping_start(RSYNC)
        pinger.ping_exit(RSYNC, 23, b"output")
        pinger.ping_exit(RSYNC, -9, b"")
    assert [call[0] for call in session.calls] == [
        "https://hc-ping.com/KEY123/rsync/start",
        "https://hc-ping.com/KEY123/rsync/23",
        "https://hc-ping.com/KEY123/rsync/fail",
    ]
    assert session.calls[1][1] == b"output" and session.calls[1][2] == 10
    assert "KEY123" not in caplog.text


@pytest.mark.parametrize(
    "session",
    [FakeSession(status=404), FakeSession(exc=backup.requests.ConnectionError("failed for /KEY123/rsync/start"))],
)
def test_pinger_failure_is_logged_not_raised(caplog, session):
    pinger = backup.HealthchecksPinger("https://hc-ping.com", "KEY123", session)
    with caplog.at_level("INFO", logger="backup"):
        pinger.ping_start(RSYNC)
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "rsync" in errors[0].getMessage()
    assert "KEY123" not in caplog.text


# --------------------------------------------------------------------------- #
# Group failure rules
# --------------------------------------------------------------------------- #


class FakeRunner:
    def __init__(self, exit_codes):
        self.exit_codes = exit_codes
        self.calls = []

    def __call__(self, command):
        self.calls.append(command)
        return self.exit_codes.get(command, 0)


def statuses(outcomes):
    return {o.command: o.status for o in outcomes}


def test_all_succeed_in_order():
    runner = FakeRunner({})
    outcomes = backup.execute_plan([RSYNC, RESTIC_CHECK, RESTIC_BACKUP, RESTIC_FORGET], runner)
    assert runner.calls == [RESTIC_BACKUP, RESTIC_FORGET, RESTIC_CHECK, RSYNC]
    assert set(statuses(outcomes).values()) == {"success"}


def test_restic_failure_skips_rest_of_restic_but_not_rsync():
    runner = FakeRunner({RESTIC_BACKUP: 3})
    skipped = []
    outcomes = backup.execute_plan(list(backup.COMMAND_ORDER), runner, skipped.append)
    assert runner.calls == [RESTIC_BACKUP, RSYNC]
    assert skipped == [RESTIC_FORGET, RESTIC_CHECK]
    assert statuses(outcomes) == {
        RESTIC_BACKUP: "failure", RESTIC_FORGET: "skipped", RESTIC_CHECK: "skipped", RSYNC: "success",
    }


def test_middle_restic_failure():
    runner = FakeRunner({RESTIC_FORGET: 1})
    outcomes = backup.execute_plan(list(backup.COMMAND_ORDER), runner)
    assert runner.calls == [RESTIC_BACKUP, RESTIC_FORGET, RSYNC]
    assert statuses(outcomes)[RESTIC_CHECK] == "skipped"


def test_rsync_failure_does_not_affect_restic():
    runner = FakeRunner({RSYNC: 23})
    outcomes = backup.execute_plan(list(backup.COMMAND_ORDER), runner)
    assert runner.calls == list(backup.COMMAND_ORDER)
    assert statuses(outcomes)[RSYNC] == "failure"


def test_cannot_start_counts_as_failure():
    runner = FakeRunner({RESTIC_BACKUP: 127})
    outcomes = backup.execute_plan([RESTIC_BACKUP, RESTIC_CHECK], runner)
    assert statuses(outcomes) == {RESTIC_BACKUP: "failure", RESTIC_CHECK: "skipped"}


def test_not_due_commands_are_not_failures():
    # commands that are not due are removed before execution, so the rest of the group runs
    runner = FakeRunner({})
    outcomes = backup.execute_plan([RESTIC_CHECK], runner)
    assert runner.calls == [RESTIC_CHECK] and statuses(outcomes) == {RESTIC_CHECK: "success"}


# --------------------------------------------------------------------------- #
# Stopping a command
# --------------------------------------------------------------------------- #


class FakeProcess:
    def __init__(self, communicate_error=None):
        self.communicate_error, self.calls = communicate_error, []

    def poll(self):
        return None

    def terminate(self):
        self.calls.append("terminate")

    def communicate(self, timeout=None):
        self.calls.append("communicate")
        if self.communicate_error:
            raise self.communicate_error

    def kill(self):
        self.calls.append("kill")

    def wait(self):
        self.calls.append("wait")


@pytest.mark.parametrize("is_windows, calls", [(True, ["communicate"]), (False, ["terminate", "communicate"])])
def test_stop_process_lets_the_command_clean_up(is_windows, calls):
    proc = FakeProcess()
    backup.stop_process(proc, is_windows)
    assert proc.calls == calls


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("x", 1), KeyboardInterrupt()])
def test_stop_process_kills_after_timeout_or_second_ctrl_c(error):
    proc = FakeProcess(error)
    backup.stop_process(proc, is_windows=True)
    assert proc.calls == ["communicate", "kill", "wait"]


# --------------------------------------------------------------------------- #
# Main flow, with fake commands
# --------------------------------------------------------------------------- #


class Flow:
    """Run main() in a temp folder, with a Python snippet in place of each command."""

    def __init__(self, folder):
        self.folder = folder
        self.log_dir = folder / "mylogs"
        self.history = folder / "run-history.csv"
        self.snippets = {}
        self.pings = []
        self.write_config()

    def write_config(self, **overrides):
        raw = full_config(logPath=str(self.log_dir), **overrides)
        (self.folder / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")

    def command(self, command, config, is_windows):
        return [sys.executable, "-c", self.snippets.get(command, f"print('output of {command}')")]

    def run(self, *args):
        return backup.main(list(args))

    def logs(self):
        return sorted(path.name for path in self.log_dir.glob("*")) if self.log_dir.exists() else []

    def log_text(self):
        [name] = self.logs()
        return (self.log_dir / name).read_text(encoding="utf-8")

    def recorded(self):
        rows, errors = backup.load_history(self.history)
        assert errors == []
        return [(row.command, row.result, row.exit_code) for row in rows]


@pytest.fixture
def flow(tmp_path, monkeypatch):
    result = Flow(tmp_path)

    class FakePinger:
        def __init__(self, base_url, ping_key):
            pass

        def ping_start(self, slug):
            result.pings.append((slug, "start"))

        def ping_exit(self, slug, exit_code, output):
            result.pings.append((slug, exit_code, output))

    monkeypatch.setattr(backup, "SCRIPT_DIR", tmp_path)
    monkeypatch.setattr(backup, "build_command", result.command)
    monkeypatch.setattr(backup, "is_windows_admin", lambda: True)
    monkeypatch.setattr(backup, "HealthchecksPinger", FakePinger)
    # main() reconfigures the global logger and the SIGTERM handler: restore them
    monkeypatch.setattr(backup.LOG, "handlers", [])
    monkeypatch.setattr(backup.LOG, "propagate", True)
    level, sigterm = backup.LOG.level, signal.getsignal(signal.SIGTERM)
    yield result
    backup.LOG.setLevel(level)
    signal.signal(signal.SIGTERM, sigterm)


def test_flow_success(flow):
    assert flow.run("--restic-forget", "--rsync", "--monitor") == 0
    [name] = flow.logs()
    assert name.endswith("_SUCCESS_resticforget_rsync.log")
    lines = flow.log_text().splitlines()
    assert "backup.py version" in lines[0]  # kept in memory before the file existed
    assert "output of rsync" in lines  # command output has no prefix
    assert lines[-1].endswith(f"Log file saved to {flow.log_dir / name}")
    assert flow.recorded() == [(RESTIC_FORGET, "SUCCESS", 0), (RSYNC, "SUCCESS", 0)]
    assert [ping[:2] for ping in flow.pings] == [
        (RESTIC_FORGET, "start"), (RESTIC_FORGET, 0), (RSYNC, "start"), (RSYNC, 0),
    ]
    assert flow.pings[-1][2] == b"output of rsync\n"


def test_flow_log_file_is_named_running_during_the_run(flow):
    flow.snippets[RSYNC] = f"import os; print(os.listdir({str(flow.log_dir)!r}))"
    assert flow.run("--rsync") == 0
    assert "_RUNNING.log" in flow.log_text()
    assert not any("RUNNING" in name for name in flow.logs())


def test_flow_failure_skips_the_group(flow):
    flow.snippets[RESTIC_FORGET] = "raise SystemExit(3)"
    assert flow.run("--restic-forget", "--restic-check", "--rsync", "--monitor") == 1
    [name] = flow.logs()
    assert name.endswith("_FAILURE_resticforget_resticcheck_rsync.log")
    assert "restic forget failed with exit code 3" in flow.log_text()
    assert flow.recorded() == [(RESTIC_FORGET, "FAILURE", 3), (RSYNC, "SUCCESS", 0)]
    assert RESTIC_CHECK not in {ping[0] for ping in flow.pings}


def test_flow_command_that_cannot_start(flow, monkeypatch):
    monkeypatch.setattr(backup, "build_command", lambda *args: [str(flow.folder / "no-such-program")])
    assert flow.run("--rsync") == 1
    assert flow.recorded() == [(RSYNC, "FAILURE", 127)]
    assert "rsync could not be started" in flow.log_text()


def test_flow_interruption(flow, monkeypatch):
    flow.snippets[RESTIC_CHECK] = "import time; print('started', flush=True); time.sleep(60)"
    monkeypatch.setattr(backup, "STOP_GRACE_SECONDS", 0.2)

    def interrupt(line):
        raise KeyboardInterrupt

    monkeypatch.setattr(backup, "log_output_line", interrupt)
    assert flow.run("--restic-check", "--rsync", "--monitor") == 1
    [name] = flow.logs()
    assert name.endswith("_FAILURE_resticcheck.log")
    assert "Interrupted" in flow.log_text()
    assert flow.recorded() == []
    assert flow.pings == [(RESTIC_CHECK, "start")]
    lock = backup.acquire_lock(flow.folder / backup.LOCK_FILE)
    assert lock is not None
    lock.release()


def test_flow_lock_held_by_another_instance(flow, capsys):
    lock = backup.acquire_lock(flow.folder / backup.LOCK_FILE)
    try:
        assert flow.run("--rsync") == 0
    finally:
        lock.release()
    assert "[WARNING] Another instance" in capsys.readouterr().out
    assert flow.logs() == [] and flow.recorded() == []


def test_flow_scheduled_runs_only_due_commands(flow, capsys):
    flow.write_config(schedule={"resticForget": "1d", "resticCheck": "500y"})
    flow.history.write_text(
        "2020-01-01T20:00:00+01:00,restic-forget,SUCCESS,0,1\n"
        "2020-01-01T20:00:00+01:00,restic-check,SUCCESS,0,1\n",
        encoding="utf-8",
    )
    assert flow.run("--restic-forget", "--restic-check", "--rsync", "--scheduled", "--monitor") == 0
    assert flow.logs()[0].endswith("_SUCCESS_resticforget_rsync.log")
    assert [row[0] for row in flow.recorded()[2:]] == [RESTIC_FORGET, RSYNC]
    assert RESTIC_CHECK not in {ping[0] for ping in flow.pings}
    assert "restic-check not due (last success 2020-01-01, next due 2520-01-01)" in capsys.readouterr().out


def test_flow_scheduled_nothing_due(flow):
    flow.write_config(schedule={"rsync": "500y"})
    flow.history.write_text("2020-01-01T20:00:00+01:00,rsync,SUCCESS,0,1\n", encoding="utf-8")
    assert flow.run("--rsync", "--scheduled") == 0
    assert flow.logs() == [] and len(flow.recorded()) == 1


def test_flow_scheduled_ignores_future_rows(flow, capsys):
    flow.write_config(schedule={"rsync": "1d"})
    flow.history.write_text("9000-01-01T20:00:00+01:00,rsync,SUCCESS,0,1\n", encoding="utf-8")
    assert flow.run("--rsync", "--scheduled") == 0
    assert len(flow.recorded()) == 2
    assert "[WARNING] Ignoring 1 row(s) dated in the future" in capsys.readouterr().out


def test_flow_dry_run_has_no_side_effects(flow, capsys):
    before = sorted(flow.folder.iterdir())
    assert flow.run("--rsync", "--monitor", "--dry-run") == 0
    assert sorted(flow.folder.iterdir()) == before and flow.pings == []
    out = capsys.readouterr().out
    assert "Would run rsync" in out and "secret-key" not in out


def test_flow_no_command_logs_to_the_config_log_path(flow):
    assert flow.run() == 1
    [name] = flow.logs()
    assert name.endswith("_FAILURE.log")
    assert not (flow.folder / "logs").exists()


@pytest.mark.parametrize("content", [None, "a: [", "version: '1'\nlogPath: 5\n"])
def test_flow_no_command_without_usable_config_logs_to_default(flow, content):
    path = flow.folder / "config.yaml"
    path.unlink() if content is None else path.write_text(content, encoding="utf-8")
    assert flow.run() == 1
    assert len(list((flow.folder / "logs").glob("*_FAILURE.log"))) == 1


def test_flow_invalid_config_still_writes_a_log(flow):
    flow.write_config(typo=1)
    assert flow.run("--rsync") == 1
    assert "unknown field 'typo'" in flow.log_text()
    assert flow.recorded() == []


def test_flow_restic_backup_needs_admin_on_windows(flow, monkeypatch):
    monkeypatch.setattr(backup, "is_windows_admin", lambda: False)
    args = backup.build_arg_parser().parse_args(["--restic-backup"])
    run = backup.BackupRun(args, backup.setup_logging(), is_windows=True)
    exit_code = run.execute()
    run.finish(exit_code)
    assert exit_code == 1
    assert "requires admin rights" in flow.log_text()
    assert flow.recorded() == []


# --------------------------------------------------------------------------- #
# Misc
# --------------------------------------------------------------------------- #


def test_version_is_semver():
    assert backup.__version__.count(".") == 2


def test_format_duration():
    assert backup.format_duration(5) == "5s"
    assert backup.format_duration(65) == "1m 05s"
    assert backup.format_duration(3725) == "1h 02m 05s"
