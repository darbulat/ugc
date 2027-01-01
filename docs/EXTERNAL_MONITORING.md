# Independent UMC monitoring

This monitor runs on the separate `reels-editing-01` Timeweb VPS. It does not
import the UMC application, install Docker, open a listener, or restart any
existing project. Python 3.12+ and the existing SSH client are sufficient.

## Checks and notifications

- Check `/miniapp/app.html` and `/admin/login` over HTTPS every 30 seconds.
  Require both HTTP 200 and the expected page content. Redirects, invalid TLS,
  timeouts and unexpected bodies fail the check. `/health` at the public nginx
  is deliberately excluded: it returns a static 200.
- After two consecutive failures, group the affected checks into one Telegram
  message. Transient single failures are silent. Repeat unresolved incidents
  after four hours. Send recovery only for incidents previously delivered.
- Persist incident state atomically. Do not acknowledge a notification until
  Telegram returns `ok: true`; retry failed delivery after five minutes.
- Use a dedicated bot owned by Kamil, posting to the private `Server Alerts`
  channel subscribed to by Kamil and Bulat. Existing alerts to Bulat are
  unchanged. The application's Telegram/MAX bots and their webhooks are not
  touched. There are no `getUpdates`, webhook changes or user broadcasts.
  Bot identity is confirmed by `getMe.is_bot` and an exact configured username
  match, rather than inferred from a username suffix.

The optional production reporter additionally checks Docker on the host,
healthy app replicas, and the existing internal admin `/health` response,
including the result of `SELECT 1`. That endpoint is accessed inside the
existing admin container; no public readiness endpoint is introduced.

The reporter checks logical, physical and encrypted configuration backups
every ten minutes. Failed queries are retried after one minute.
Only three distinct failed attempts
make the S3 check unhealthy. Telegram sends an S3 check alert after 15 more
minutes of failure. A successful check before that deadline clears the timer.
Recovery is sent only after a delivered alert. The six-hour database backup
cycle has one hour of grace. Repeated reads of the same cached failure do not
increase the attempt count. The reporter parses the creation timestamp from
the filename, rather than trusting the upload date: migrating an old archive
does not make it fresh. It compares
the remote size, SHA-256 metadata and payload ETag with the local archive.
DB fingerprints are cached against inode, size and mtime. The host hashes
the newest encrypted recovery archive in the operational recovery directory
and passes only its metadata on stdin to the backup container. No dumps are
downloaded or decrypted. The external host receives timestamps, fixed status
fields and bucket usage. A failed S3 request leaves upload status unknown.

### Backup alert delivery

| Condition | Server Alerts | Private chat with the monitoring bot |
|---|---|---|
| Backup worker stopped or dump failed | Yes | Yes |
| Logical or physical database backup missing or older than 7 h | Yes | Yes |
| Scheduled configuration archive missing after 15 min, or older than 7 h | Yes | Yes |
| New archive unconfirmed in S3 after 15 min, including integrity mismatch | Yes | Yes |
| Sustained inability to query S3 | Yes | No |
| Bucket usage, all prefixes, decimal 10 GB limit | ≥80% | ≥95% |

The UTC configuration schedule follows `config/recovery.cron`, at minute 20
every six hours. Allow one probe interval plus confirmation time after a
deadline. A bounded check for explicit pg_dump and pg_basebackup errors in
the backup worker logs supplements the age check. The reporter keeps only
the dump type and failure time until it sees a newer local archive. A probe
timeout or log rotation cannot clear the failure. The freshness check still
runs when logs are unavailable.
These checks do not prove that a restore will succeed.

Keep the existing `chat_id` for Server Alerts. On the external monitor with
the SSH snapshot enabled, set `backup_private_chat_id` in its private JSON
to the approved positive numeric Telegram chat ID used for the owner's
existing direct dialogue with the same monitoring bot. The bot username
identifies the sender. A null or omitted private ID preserves channel-only
delivery. Do not copy this setting to the peer monitor or commit a real ID.
The bot must already have permission to message the recipient.

Install the reporter first. Check for local timestamps for all three kinds
and `used_bytes` after the old cache expires, then run the updated external
monitor with `--check` before activation. That command only reads probes.
The running service checks the bot and each destination separately. Each
destination has its own persisted acknowledgements, retry timer and four-hour
reminders. Only recipients of a confirmed alert receive a recovery. A dropped
Telegram response after delivery can still result in a retry. To disable DMs,
remove only the private ID and restart the external monitor. Keep its state.

For isolated failure simulations run
`uv run pytest -q tests/unit/test_external_monitor.py tests/unit/test_backup_monitor.py`.

On the UMC production host, use `journalctl -t umc-monitor-snapshot` to see
failed S3 attempts. Each attempt logs its stage and a fixed error category,
such as `stage=list_objects reason=read_timeout` or
`stage=head_object reason=access_denied`. An `execution_timeout` means the
entire container probe exceeded its 12-second limit. Cached results produce
no additional entries. The journal includes only the stage and category from
each failure.

## Resource and isolation settings

`config/monitoring/umc-external-monitor.service` specifies:

- `MemoryMax=512M`, `MemoryHigh=384M`, `CPUQuota=25%` (0.25 CPU), `TasksMax=32`;
- a dynamic unprivileged user, private temporary directory and read-only
  system/home protection;
- retry startup every 30 seconds without a finite restart budget, so a long
  Telegram/network outage cannot leave the monitor permanently stopped;
- credentials in systemd's private credential directory, with source files
  readable only by root; incident state in the monitor's private StateDirectory;
- lower CPU priority and a higher OOM kill score than normal projects, to
  avoid preferentially sacrificing existing video workers under pressure.

The RAM value is a ceiling, not an allocation or a guarantee about the whole
host. Audit found a video worker peak around 5.2 GiB with a 7 GiB limit on the
8 GB VPS. Check actual monitor consumption after activation. Do not change
the existing worker's settings as part of this deployment.

## Staged installation

Use reviewed source merged to main. Copy only the two standalone scripts to
an immutable release directory under `/opt/umc-external-monitor/releases/`,
with a `current` symlink. Keep configuration under `/etc/umc-external-monitor/`.
Do not use the dirty production checkout as a build/source context.

1. Copy `external-monitor.example.json` to `config.json`. Set the actual
   channel/supergroup numeric ID and the dedicated bot's `bot_username`.
   Initially leave `snapshot` null. Keep credentials out of this JSON file.
2. Run the script with `--config ... --check`. This performs read-only page
   checks and sends no Telegram messages.
3. The owner enters the dedicated token directly into the VPS console:

   ```sh
   python3 /opt/umc-external-monitor/current/external_monitor.py \
     --config /etc/umc-external-monitor/config.json --configure-token
   ```

   Input is hidden. The helper verifies the bot identity, destination type and
   publication rights before creating `telegram-token` with mode 0600. It
   refuses to overwrite an existing credential. Never paste tokens into chat,
   shell command arguments or Git. Do not reset or reuse the application's bot.
4. Install the unit. Validate it with `systemd-analyze verify`, reload systemd
   metadata and enable/start **only** `umc-external-monitor.service`. A
   daemon-reload does not restart other projects. Check actual MemoryMax,
   CPUQuotaPerSecUSec, MemoryCurrent, logs and public probes after activation.
5. If agreed with the channel owner, send one clearly labelled technical
   test notification to `Server Alerts`. Do not inject production failures.

## Optional least-privilege reporter access

This requires a separate explicit access grant before activation. Generate a
new key on the monitoring VPS; never copy a developer's existing private key.
Its production `authorized_keys` entry must have `restrict`, the VPS source IP,
and a fixed `command` running the reviewed `monitor_snapshot.py`. No shell,
PTY, port forwarding, agent forwarding or caller-controlled command is allowed.
The production `deploy` account already has Docker access; the restricted key
can only request the allowlisted health report. The script does not interpret
`SSH_ORIGINAL_COMMAND`, modify application data or invoke stop/start/restart.

Pin the already verified production host key in
`/etc/umc-external-monitor/known_hosts`. Keep StrictHostKeyChecking enabled.
Install the reporter under a separate operational directory owned by deploy,
not over existing operational scripts or Compose files.

Only after that grant, add `external-monitor-reporter.conf` as a unit drop-in
and set:

```json
{
  "snapshot": {
    "host": "31.59.106.143",
    "user": "deploy",
    "known_hosts": "/etc/umc-external-monitor/known_hosts"
  }
}
```

Run `--check` with the reporter credential available, then restart only the
monitor to apply its optional new input. Production apps, databases, nginx
and Docker do not require a restart or configuration replacement.

## Monitoring the monitor itself

### Peer monitoring without an external account

`umc-peer-monitor.service` runs as a user service for `deploy` on the UMC
host, outside Docker. Enable user lingering so the user manager starts at
boot and survives SSH logout. Every 30 seconds it checks for recent real
queries from the existing Timeweb monitor, without any new SSH connection
or key. Validate the
resource limits on the actual delegated user cgroup: 128 MiB and 0.25 CPU.
Do not restart the existing application or Docker services.

Install the merged standalone script under
`~/.local/share/umc-peer-monitor/releases/<commit>/`, with a `current`
symlink. Keep the owner-only configuration and alert bot token under
`~/.config/umc-peer-monitor/` (directory 0700, credential 0600). The owner
enters the same dedicated alert bot token through hidden input; transmit it
only via SSH stdin, never command arguments, chat or shell history. Store no
customer bot credentials. Put the unit in `~/.config/systemd/user/` and
enable only `umc-peer-monitor.service` with `systemctl --user`.

The peer configuration is `config/monitoring/peer-monitor.example.json`.
Deploy the merged reporter under a new immutable release directory and
update only its existing dedicated forced-command key entry to that path,
keeping `restrict`, the source IP and every unrelated key unchanged. The
reporter's response schema and operations stay backward compatible; the
Timeweb service keeps running during this update.

The reporter records only source IP and generation time when SSH provides
the expected original command `umc-monitor-snapshot`. Local deployment
checks and unrelated commands do not advance the heartbeat. The owner-only
metadata file is `~/.cache/umc-monitor/last-peer-query.json`; no token or
application data goes into it. A failed metadata write must not break the
existing health response. Queries still count when Docker is unavailable,
so the reverse monitor remains independent of Docker.

A query older than 90 seconds is unhealthy. Two consecutive failed
30-second polls cause an alert from UMC to Server Alerts. Expected detection
of a missing Timeweb monitor is roughly 2–3 minutes, plus Telegram delivery;
recovery follows the next confirmed query. This is a timing estimate, not a
guaranteed SLA. A missing heartbeat can mean a host, process or connectivity
problem; it does not prove that the VPS powered off.

Mutual monitoring detects one unavailable host while the other is
operational; simultaneous loss of both hosts needs a third independent
observer. A failed initial delivery whose incident has already recovered
must not leave obsolete retry state blocking subsequent notifications.

### Third independent observer

A third observer is not configured. A future always-on Mac mini on a separate
internet connection can check both public UMC pages and Timeweb availability,
then post directly to Server Alerts. It must run automatically after reboot
and login/logout, stay awake, and hold only a dedicated notification token.
It needs no production database, backup credentials, or general SSH access.

This is a future option, not part of the current installation. Losing power
or internet at the Mac mini would also remove that observer. The existing
server-to-server checks remain necessary.

## Rollback

Disable/stop only `umc-external-monitor.service`, or return its `current`
symlink/config to the previous release and restart only this monitor. Revoke
only its dedicated reporter public-key line if the optional grant is removed.
Keep existing apps, alerts, databases, Docker and all volumes in place.
