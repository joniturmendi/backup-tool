# backup-tool

`backup.py` is a Python script that backs up a set of folders with [restic](https://restic.net/) (to any restic repo, e.g. Backblaze B2) and/or [rsync](https://rsync.samba.org/) (to a NAS over SSH). It runs on Windows (rsync goes through WSL) and on Linux, including Termux on Android.

What it does:

- Runs `restic backup`, `restic forget --prune`, `restic check` and `rsync`. You pick which ones.
- Optionally decides which of those are due, based on a per-command minimum interval and a local run history. This lets each device use one simple trigger (see [Scheduling](#scheduling)).
- Optionally reports every command to [Healthchecks.io](https://healthchecks.io/) (see [Monitoring](#monitoring)).
- Logs to the console and to one log file per run.
- Allows only one instance at a time per device.

## Prerequisites

- Python 3.11+ installed and available on PATH
- restic installed and available on PATH
- rsync installed (on Windows: via WSL; on Linux/Android: native)
- Windows only: WSL
- Windows only: Administrator rights for `--restic-backup` (required for VSS snapshots)
- Only if `--monitor` is used: a Healthchecks.io project per device, with the checks for the commands to monitor manually created on the dashboard using the slugs described in [Monitoring](#monitoring)

## Installation

```shell
git clone <this repo> backup-tool
cd backup-tool
python -m pip install -r requirements.txt
cp config.example.yaml config.yaml   # then edit config.yaml
```

### Virtual environment (optional)

A virtual environment is not required, but it is recommended: it keeps the dependencies separate from the system Python. Some Linux distros (e.g. recent Debian and Ubuntu) also block `pip install` outside one, with an `externally-managed-environment` error. Create and activate it before the `pip install` step above:

```shell
python -m venv .venv
.venv\Scripts\Activate.ps1     # Windows (PowerShell)
source .venv/bin/activate      # Linux/Termux
```

Activation only lasts for the current terminal. Scheduled runs must therefore call the Python of the virtual environment by its path, or the script will not find its dependencies: `.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on Linux/Termux.

### Restic repo

If you use the restic commands, the restic repo must be initialized before the first run. The script does not do it.

## Usage

```shell
python backup.py [--restic-backup] [--restic-forget] [--restic-check] [--rsync]
                 [--config-file PATH] [--log-path DIR]
                 [--monitor] [--scheduled] [--dry-run] [-V] [-h]
```

You must pass at least one command (`--restic-backup`, `--restic-forget`, `--restic-check` or `--rsync`). Commands always run in the order listed below, whatever order you pass them in.

### Commands

| Arg               | What it runs |
|-------------------|--------------|
| `--restic-backup` | `restic backup --repo <resticRepo> --skip-if-unchanged --group-by '' --password-file <resticPasswordFile> [--use-fs-snapshot] <resticBackupExtraArgs> <backupPaths>`. `--use-fs-snapshot` (VSS) is added only on Windows. |
| `--restic-forget` | `restic forget --prune --repo <resticRepo> --group-by '' --password-file <resticPasswordFile> <resticForgetArgs>` |
| `--restic-check`  | `restic check --repo <resticRepo> --password-file <resticPasswordFile> <resticCheckExtraArgs>` |
| `--rsync`         | `rsync -aR --delete --timeout=3600 --stop-after=1380 --info=stats2 -hh -e 'ssh -p <nasSSHPort> -i <sshKeyPath> -o BatchMode=yes' <rsyncExtraArgs> <backupPaths> <nasUser>@<nasHost>:<rsyncTargetFolder>` |

Notes on the commands:

- `''` is an empty argument. The script never runs commands through a shell; each argument is passed separately.
- On Windows, rsync runs as `wsl --exec rsync ...`, and each backup path is converted to a WSL path: `C:\Users\x\Docs` becomes `/mnt/./c/Users/x/Docs`. The `/./` works with `-R`, so the files land on the NAS under `c/Users/x/Docs`.
- `-o BatchMode=yes` makes ssh fail right away instead of waiting for input (an unknown host key, a key passphrase), so an unattended run never hangs. Add the NAS to `known_hosts` once by hand, and use a key without a passphrase.
- `--stop-after=1380` stops rsync after 23 hours. rsync then exits with a non-zero code, so the run counts as a failure and is retried on the next call.
- The two groups, restic and rsync, are independent. If a command fails, the rest of its group is skipped, but the other group still runs. For example, a failed `restic backup` skips `restic forget` and `restic check`, but `rsync` still runs.
- A command that cannot be started (e.g. `restic` is not on PATH) counts as failed, with exit code `127`.
- stdout and stderr are merged and streamed live to the console and to the log file.

### Options

| Arg                  | Description |
|----------------------|-------------|
| `--config-file PATH` | Config file to use. Default: `config.yaml` next to the script. If the file does not exist, the script exits with an error. |
| `--log-path DIR`     | Folder for the log files. Default: `logPath` from the config, otherwise a `logs` folder next to the script. The folder is created if needed. |
| `--monitor`          | Send Healthchecks.io pings for every executed command. |
| `--scheduled`        | Only run the commands that are due according to the `schedule` config block. Meant for the automatic trigger only. |
| `--dry-run`          | Validate the config and show what would run (with `--scheduled`, also which commands are due), without running anything, writing the history, sending pings, creating a log file, checking admin rights or taking the lock. Exits 0 if the config is valid, 1 otherwise. |
| `-V`, `--version`    | Show the script version and exit. |
| `-h`, `--help`       | Show the usage help. |

### Examples

```shell
# Back up with restic only
python backup.py --restic-backup

# Full run with monitoring, using a specific config file
python backup.py --restic-backup --restic-forget --restic-check --rsync --monitor --config-file C:\backup_config\config.yaml

# See what a scheduled run would do right now
python backup.py --restic-backup --restic-forget --restic-check --rsync --scheduled --dry-run

# Scheduled run (what the automatic trigger calls)
python backup.py --restic-backup --restic-forget --restic-check --rsync --monitor --scheduled
```

On Windows, `--restic-backup` needs an elevated terminal ("Run as administrator").

## Configuration

The config is a YAML file. [`config.example.yaml`](config.example.yaml) is an example config file and lists every possible field:

| Field                   | Type                        | Required                                                    | Default |
|-------------------------|-----------------------------|-------------------------------------------------------------|---------|
| `version`               | string                      | Always                                                      | |
| `backupPaths`           | non-empty list of strings   | Always                                                      | |
| `logPath`               | string                      | No                                                          | `logs` next to the script |
| `resticRepo`            | string                      | If `--restic-backup`, `--restic-forget` or `--restic-check` | |
| `resticPasswordFile`    | string                      | If `--restic-backup`, `--restic-forget` or `--restic-check` | |
| `resticEnvFile`         | string                      | No                                                          | No extra environment variables |
| `resticBackupExtraArgs` | list of strings             | No                                                          | Empty |
| `resticForgetArgs`      | list of strings             | No                                                          | `--keep-daily=7`, `--keep-weekly=8`, `--keep-monthly=12` |
| `resticCheckExtraArgs`  | list of strings             | No                                                          | Empty |
| `nasHost`               | string                      | If `--rsync`                                                | |
| `nasSSHPort`            | integer between 1 and 65535 | No                                                          | `22` |
| `nasUser`               | string                      | If `--rsync`                                                | |
| `sshKeyPath`            | string                      | If `--rsync`                                                | |
| `rsyncTargetFolder`     | string                      | If `--rsync`                                                | |
| `rsyncExtraArgs`        | list of strings             | No                                                          | Empty |
| `healthchecksPingKey`   | string                      | If `--monitor`                                              | |
| `healthchecksBaseUrl`   | string                      | No                                                          | `https://hc-ping.com` |
| `schedule`              | map (see [Scheduling](#scheduling)) | No                                                  | No intervals (every command is always due) |
| `historyFile`           | string                      | No                                                          | `run-history.csv` next to the script |

Field details:

- `version` is the version of the config format, written as a quoted string. It only changes when the format changes in a backwards-incompatible way. It is unrelated to the script version (`--version`).
- `backupPaths`: on Windows, each entry must be an absolute path with a drive letter, e.g. `C:\Users\example\Documents`. UNC paths (`\\server\share`) and relative paths are rejected.
- `resticForgetArgs` is the retention policy. If you set it, it replaces the default completely.
- `sshKeyPath`: on Windows, this is a path inside WSL (e.g. `~/.ssh/my_rsync_key`), because rsync runs in WSL.
- `healthchecksBaseUrl` can point to a self-hosted Healthchecks instance.
- A leading `~` is expanded in `resticPasswordFile`, `resticEnvFile`, `logPath`, `historyFile` and, on Linux, `backupPaths`.
- Relative paths in the config are resolved against the current working directory. Use absolute paths, since a scheduler may start the script from a different folder.

### Validation

The whole config is checked right after it is loaded, before any command runs. The script reports every problem it finds, naming the field and the value it found, and then exits with code 1. It checks for:

- A missing required field. Fields needed by a command are only required when that command's arg is passed.
- A field with the wrong type or an invalid value.
- An unknown key, at the top level or inside `schedule`. This catches typos such as `backupPath`.

Every field that is present is checked, even if no command uses it. `version` is checked first: if it is missing or not supported, only that error is shown.

### Restic environment file

`resticEnvFile` points to a file of environment variables that are passed only to the restic commands, never to rsync. It typically holds the repository credentials:

```shell
# restic.env
AWS_ACCESS_KEY_ID=your-b2-key-id
AWS_SECRET_ACCESS_KEY=your-b2-application-key
```

- One `KEY=VALUE` per line. Blank lines and lines starting with `#` are ignored. There is no variable expansion (`$HOME` stays as written).
- If the file is missing, or a line is malformed, the script shows an error (with the line number) and exits.
- Values are never logged. Only the variable names are.

## Scheduling

### How it works

Configuring a different schedule per command on each platform's scheduler is tedious. Instead, give each device one trigger that runs the script often (e.g. daily at 20:00, or every few hours), always with every command and `--scheduled`:

```shell
python backup.py --restic-backup --restic-forget --restic-check --rsync --monitor --scheduled
```

The script then checks each command against its minimum interval in the `schedule` config block and the run history, and only runs the commands that are due:

```yaml
schedule:
  resticBackup: 1d   # at most once per day
  resticForget: 1w   # once per week
  resticCheck: 1m    # once per MONTH
  rsync: 1d
```

- An interval is `<positive integer><unit>`, where the unit is `d` (days), `w` (weeks), `m` (**months, not minutes**) or `y` (years). Examples: `1d`, `2d`, `1w`, `3m`, `1y`.
- A command is due when `today >= date of its last successful run + interval`. Only calendar dates count, not times, so small changes in trigger time or command duration never skip a day.
- Months and years are calendar months and years. If the target month has no such day, the last day of the month is used (Jan 31 + `1m` = Feb 28 or 29; Feb 29 + `1y` = Feb 28).
- A run's date is the date it started. An rsync that starts at 20:00 and ends at 03:00 counts for the start date. The date is taken as written in the history, so time zone or DST changes never move a run to another day.
- A command with no interval in `schedule` (or no `schedule` block at all) is always due. So is a command with no successful run in the history.
- Only successful runs count. A failed command is retried on the next call.
- A command that is not due is skipped quietly. It is not a failure, so the rest of its group still runs. No pings are sent for it, and it is left out of the log filename.
- If nothing is due, the script logs that, creates no log file, and exits with 0.

Triggering more often than the shortest interval is safe, and recommended on devices that may be off or offline at trigger time (like a phone). The first successful run of the day counts, and later triggers that day skip what already succeeded.

Pass all the commands in a single call (not one call per command), so the group failure rules and the single log file per run keep working.

Without `--scheduled` (e.g. a manual run from a terminal), the `schedule` block is ignored and every command you pass runs. The result is still recorded, so a successful manual run resets that command's interval.

### Run history file

Every executed command is appended to a CSV file (`historyFile`, default `run-history.csv` next to the script):

```csv
started_at,command,result,exit_code,duration_seconds
2026-11-07T20:00:03+01:00,restic-backup,SUCCESS,0,412
2026-11-07T20:06:55+01:00,restic-forget,SUCCESS,0,95
2026-11-07T20:08:30+01:00,rsync,FAILURE,23,1804
```

- A row is written right after each command finishes, with or without `--scheduled`. Commands that were not due, skipped after a failure, or interrupted are not recorded.
- The file is only appended to, never rewritten. It is read only when `--scheduled` is passed.
- Malformed rows are reported as errors (with the line number) and ignored. They do not change the exit code.
- Rows dated in the future (e.g. written while the device clock was wrong) are ignored with a warning, so they cannot keep a command from being due.
- The file holds per-device state. Do not share it between devices: don't commit it to git or put it in a synced folder. If it is lost, every scheduled command just runs on the next call.

### Windows: Task Scheduler

Create one task that runs as administrator, as your own user (the one that owns the WSL distro), with "Run task as soon as possible after a scheduled start is missed" enabled. In the Task Scheduler GUI:

1. **General**: run as your own user, select "Run only when user is logged on" and tick "Run with highest privileges".
2. **Triggers**: e.g. Daily at 20:00.
3. **Actions**: Program `python.exe` (full path; with a [virtual environment](#virtual-environment-optional), `"C:\backup-tool\.venv\Scripts\python.exe"`), arguments `C:\backup-tool\backup.py --restic-backup --restic-forget --restic-check --rsync --config-file 'C:\backup_config\config.yaml' --monitor --scheduled`, start in `C:\backup-tool`.
4. **Conditions**: on a laptop, untick "Start the task only if the computer is on AC power". It is ticked by default, together with "Stop if the computer switches to battery power", so a backup would not start on battery, and unplugging the laptop would stop a running one.
5. **Settings**: tick "Run task as soon as possible after a scheduled start is missed".

#### Hide the console window (optional)

With "Run only when user is logged on" selected in **General**, the task opens a console window for the whole run. To hide it, start the script through PowerShell, with this in **Actions**:

- **Program**: `"C:\Program Files\PowerShell\7\pwsh.exe"` (PowerShell 7), or `"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"` (Windows PowerShell, included in Windows).
- **Arguments** (use the full path of your `python.exe`):

  ```text
  -NoProfile -NonInteractive -WindowStyle Hidden -Command "& 'C:\backup-tool\.venv\Scripts\python.exe' C:\backup-tool\backup.py --restic-backup --restic-forget --restic-check --rsync --config-file 'C:\backup_config\config.yaml' --monitor --scheduled; exit $LASTEXITCODE"
  ```

- **Start in**: `C:\backup-tool`.

Notes:

- The window may still flash briefly when the task starts, because PowerShell can only hide it once it is running.

### Android: Termux

On Android, the script runs inside [Termux](https://termux.dev/), a Linux terminal environment. Install Termux from F-Droid or its GitHub releases, then install the prerequisites and follow [Installation](#installation) from the Termux shell:

```shell
pkg upgrade
pkg install python restic rsync openssh git
termux-setup-storage   # only if you back up shared storage, e.g. /storage/emulated/0/DCIM
```

Clone the repo in the Termux home folder, so that it ends up in `~/backup-tool` (`/data/data/com.termux/files/home/backup-tool`). The automation scripts below expect it there; if you clone it somewhere else, adjust their paths.

Once a manual run works, automate it with one of the two options below.

Both options let Android keep the schedule. No daemon has to stay alive in Termux, and the schedule survives reboots. The examples aim for a nightly run around 04:00, only on the home Wi-Fi.

| | `termux-job-scheduler` | Tasker |
|---|---|---|
| Android mechanism | JobScheduler: inexact, runs when the system sees fit | AlarmManager: exact alarms that wake the phone |
| Timing | Approximate. On battery, Doze delays jobs to maintenance windows; while charging, they run close to on time | On time, even in Doze |
| Home Wi-Fi check | In the wrapper script | Tasker's Wi-Fi Connected context |
| Retries | The hourly trigger retries failed commands until the window ends | Only if you build them |
| Extra apps | Termux:API (free) | Tasker (paid) + Termux:Tasker |

For either option:

- Set an interval for every command in the `schedule` block (e.g. `resticBackup: 1d`, `rsync: 1d`). If the trigger fires more than once a night, `--scheduled` is what keeps each command to one successful run per interval.
- Set Termux (and Termux:API or Tasker) to "Unrestricted" in Android's battery settings. Otherwise Android may cut the network or suspend the backup mid-run.
- Reading the Wi-Fi name needs location permission and location turned on.

`termux-wake-lock` in the scripts below keeps Android from suspending Termux while the backup runs.

If you installed the dependencies in a [virtual environment](#virtual-environment-optional), replace `python backup.py` with `.venv/bin/python backup.py` in the scripts below.

#### Option A: `termux-job-scheduler`

1. Install the Termux:API app, from the same source as Termux (F-Droid or GitHub), then run `pkg install termux-api`. Grant Termux:API the location permission.
2. Create `~/backup-tool/termux-backup.sh` and make it executable with `chmod +x`. The job fires every hour; the script only goes on between 04:00 and 07:59 and on the home Wi-Fi:

   ```sh
   #!/data/data/com.termux/files/usr/bin/sh
   HOME_SSID="YourHomeWifi"

   # Only between 04:00 and 07:59
   hour=$(date +%H)
   [ "$hour" -ge 4 ] && [ "$hour" -lt 8 ] || exit 0

   # Only on the home Wi-Fi
   ssid=$(termux-wifi-connectioninfo | python -c 'import json,sys; print(json.load(sys.stdin).get("ssid",""))')
   [ "$ssid" = "$HOME_SSID" ] || exit 0

   termux-wake-lock
   cd ~/backup-tool
   python backup.py --restic-backup --restic-forget --restic-check --rsync --monitor --scheduled
   termux-wake-unlock
   ```

3. Schedule it: every hour, on an unmetered network (Wi-Fi), and kept across reboots:

   ```shell
   termux-job-scheduler --job-id 1 --script ~/backup-tool/termux-backup.sh \
       --period-ms 3600000 --network unmetered --persisted true
   ```

   If the phone is charging, Doze is off and the job runs close to on time. On battery, Doze may delay the backup to the next maintenance window, or until you first use the phone in the morning; widen the window in the script (e.g. `-lt 12`) so that run still counts. To never run the backup on battery, add `--charging true`: on a night the phone isn't plugged in before the window ends, there is no backup.

Check the job with `termux-job-scheduler --pending`, and remove it with `termux-job-scheduler --cancel --job-id 1`.

#### Option B: Tasker

1. Install Tasker and the Termux:Tasker plugin, from the same source as Termux. In Android's app settings, grant Tasker the "Run commands in Termux environment" permission.
2. Follow the Termux:Tasker plugin configuration in <https://github.com/termux/termux-tasker>.
3. (Optional) In Tasker, go to **Preferences → Monitor** and disable both **Show Notification Icon** and **Show Notification Icon (No Active Profiles)**. This is recommended to avoid unnecessary notifications.
4. Create `~/.termux/tasker/termux-backup.sh` and make it executable with `chmod +x`. Termux:Tasker only runs scripts from `~/.termux/tasker/`. Tasker checks the time and the Wi-Fi, so the script has no gates:

   ```sh
   #!/data/data/com.termux/files/usr/bin/sh
   termux-wake-lock
   cd ~/backup-tool
   python backup.py --restic-backup --restic-forget --restic-check --rsync --monitor --scheduled
   termux-wake-unlock
   ```

5. In Tasker, create a profile with two contexts:
   - **Time**: 04:00.
   - **State → Net → Wifi Connected**: your home Wi-Fi's SSID.
6. Give it a task with the action **Plugin → Termux:Tasker**, set to run `termux-backup.sh`.

If the phone isn't on the home Wi-Fi at 04:00, that night is skipped.

## Monitoring

With `--monitor`, every executed command is reported to Healthchecks.io.

- Each device has its own Healthchecks.io project, so each device has its own ping key (`healthchecksPingKey`). The checks use the same slugs on every device.
- Create the checks by hand on the dashboard, each with its own period and grace time. The script never creates checks itself.

| Command           | Check slug      |
|-------------------|-----------------|
| `--restic-backup` | `restic-backup` |
| `--restic-forget` | `restic-forget` |
| `--restic-check`  | `restic-check`  |
| `--rsync`         | `rsync`         |

For each executed command, the script sends:

- `<healthchecksBaseUrl>/<healthchecksPingKey>/<slug>/start` right before the command starts.
- `<healthchecksBaseUrl>/<healthchecksPingKey>/<slug>/<exitcode>` right after it ends, with the command's output (the last 100 KB) as the body. Exit codes outside 0–255 are sent as `/fail`.

No pings are sent for commands that were skipped or not due. So with `--scheduled`, set each check's period to its command's interval, plus some grace time (e.g. 1 month plus a few days for `resticCheck: 1m`).

Each ping has a 10-second timeout and up to 3 retries. A failed ping (network error, timeout, non-2xx response such as a 404 for a missing check) is logged as an error. It never stops the script or changes its exit code. The ping key is masked (`****`) in the logs.

## Logging

Every phase is logged to the console (INFO in the default color, SUCCESS green, WARNING yellow, ERROR red) and to a log file, in the format `[YYYY-MM-DD HH:MM:SS] [LEVEL] message`. Command output is logged as is, without the prefix.

Each run that executes a command, or ends with an error, writes one log file:

```
<start timestamp>_<SUCCESS|FAILURE>_<commands>.log
2026-11-07_20-00-00_SUCCESS_resticbackup_resticforget_rsync.log
2026-11-07_20-00-00_FAILURE.log      # e.g. an invalid config: no command ran
```

- `<commands>` lists the executed commands, plus those skipped because an earlier command in their group failed. Commands that were not due are left out.
- While the run is in progress, the file is named `<timestamp>_RUNNING.log`. It is renamed when the script ends, even after an error or Ctrl+C. A leftover `RUNNING` file means the run was killed.
- No log file is created when nothing was due, when another instance is running, or for `--dry-run`.
- The last log line shows the path of the saved log file.

## Single instance

Only one instance runs at a time on a device. The script locks `backup.lock` next to the script right after validating the config. If another instance holds the lock, the script logs a warning and exits with 0, without a log file. The OS releases the lock automatically if the process dies.

## Interruption

On Ctrl+C (or SIGTERM on Linux), the script stops the running command and exits with code 1. The command gets up to 60 seconds to finish cleanly, so that restic can remove its lock from the repo; press Ctrl+C again to kill it right away. If restic is killed, later commands may fail with "repository is already locked" until you run `restic unlock`. The script runs no further commands, records no history row for the interrupted command, and sends no more pings. It only finishes the log file.

## Exit codes

| Code | Meaning |
|------|---------|
| `0`  | All executed commands succeeded. Also: nothing was due, another instance is running, `--help`, `--version`, and a successful `--dry-run`. |
| `1`  | Any error: no command passed, invalid or missing config, missing admin rights, a failed command (including one that could not start), or an interrupted script. |
| `2`  | argparse rejected the args (e.g. an unknown option). |

## Notes

- To have the log files of a device available on the backups, `logPath` can point to a folder that is already included in the backup paths. In that case there are always new items (the logs) to back up, so `--skip-if-unchanged` never takes effect.
- Each device must use its own restic repo, because `--restic-forget` groups all the snapshots of the repo together (`--group-by ''`), so a shared repo would apply the retention policy across devices.
- On Windows, the Task Scheduler task must run as the same user that owns the WSL distro (with "Run with highest privileges"), not as SYSTEM or another account, or `wsl` will not find the distro.
- On Windows, the script assumes WSL mounts the drives under the default `/mnt`. If `root` was changed in `/etc/wsl.conf`, the rsync paths will be wrong.
- In the config file, Windows paths must be unquoted or single-quoted, since in double quotes `\U` (and other backslash sequences) are invalid escapes.
- Security recommendation: Lock down the permissions of every file that holds a secret: `resticPasswordFile`, `resticEnvFile` and `config.yaml` (it holds the Healthchecks ping key, and the repo credentials if they are part of the `resticRepo` URL). Use `chmod 600` on Linux/Termux and, on Windows, an ACL that only lets your user and Administrators read them. For example, on Windows:

  ```powershell
  icacls C:\backup_config\secrets\restic_repo_pass.txt /inheritance:r /grant:r "${env:USERNAME}:R" "Administrators:F"
  icacls C:\backup_config\secrets\restic.env /inheritance:r /grant:r "${env:USERNAME}:R" "Administrators:F"
  icacls C:\backup-tool\config.yaml /inheritance:r /grant:r "${env:USERNAME}:R" "Administrators:F"
  ```

  After this, editing those files needs an editor run as administrator.

## Development

The pure logic (config validation, scheduling, history parsing, command building, log names, ping URLs, group failure rules) lives in `backup.py`. The unit tests cover it, and also the main flow (schedule, lock, log files, interruption) with fake commands. They need neither restic, rsync, WSL, the network nor admin rights:

```shell
python -m pip install -r requirements-dev.txt
python -m pytest
```

## License

This project is licensed under the [MIT License](LICENSE).
