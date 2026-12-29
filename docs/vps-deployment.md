# Scout on an existing Ubuntu EC2 instance

The original EC2 installation used application commit `4f6268c` with the [deployment files](../deploy). Read `/opt/scout/app/SCOUT_RELEASE` to identify the installed release before upgrading. Use a dedicated unprivileged `scout` account and a Python virtual environment. The collector and bot use outgoing connections and the AI workers use Scout's existing sandbox and destination controls. The deployment uses systemd and a local SQLite database. Its paths are confined to Scout's own release, credentials, units, journal namespace, and state.

## 1. Read-only target preflight

Connect with the instance's existing authorized SSH or Systems Manager access. Verify the host fingerprint using a trusted source. From the local Scout checkout, run the inventory over SSH.

```sh
scout_target='ubuntu@YOUR_EXISTING_HOST'
ssh "$scout_target" 'python3 -' < deploy/host-check.py
```

| Check | Requirement |
| --- | --- |
| CPU and memory | Check actual available CPUs and memory while the existing workload is running. Start with one editorial worker and run the first editorial and research jobs sequentially. |
| Disk | Check free space under `/opt` and `/var/lib`. The unpacked x86-64 Codex binaries used about 343 MiB in staging. Allow additional space for the release and venv, staging copies, SQLite and its WAL, seven database snapshots, and the Scout journal. Use a local filesystem for SQLite. |
| Python and SQLite | Python 3.12 or later with `venv`. Use SQLite with FTS5 for normal editorial memory retrieval. |
| Node.js and Codex | The pinned Codex npm wrapper declares Node 16 or later. Use a maintained Node version to fetch the package on the staging machine. The VPS runs the native Codex CLI 0.177.0 and its matching Code Mode host directly, so it can use its existing Node configuration as-is. |
| Bubblewrap | Install the Ubuntu package and verify unprivileged user and mount namespaces. Run the second check under the exact Scout systemd policy before enabling the AI workers. |
| systemd | Use the system manager with `LoadCredential=` and namespaced journaling available. The inventory includes the systemd version. |

Ubuntu 24.04 can restrict unprivileged user namespaces through AppArmor. If the Scout check is denied, keep both AI workers off and inspect the denial with the host administrator. Any authorized AppArmor adjustment should be limited to the executable and policy used by Scout. The deployment uses the existing global namespace and firewall policies. [Ubuntu namespace restrictions](https://documentation.ubuntu.com/release-notes/24.04/) · [EC2 SSH prerequisites](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/connect-linux-inst-ssh.html)

On the existing Ubuntu 26.04 EC2 target, Bubblewrap passed with AppArmor's user-namespace restriction enabled. The AI units need to mount their own `/proc`. Testing under the unprivileged Scout account confirmed that systemd's `ProtectKernelTunables=yes` mount prevents that operation. That setting is applied to the collector, bot and backup units. The AI units keep their empty capability bounding set, unprivileged identity, read-only application files and Scout's private Bubblewrap namespace.

## 2. Stage the pinned application and native CLI

On the local staging machine, select the native package from the verified target architecture.

```sh
set -eu
scout_arch=$(ssh "$scout_target" uname -m)
case "$scout_arch" in
  x86_64) scout_pkg=x64; scout_triplet=x86_64-unknown-linux-musl ;;
  aarch64) scout_pkg=arm64; scout_triplet=aarch64-unknown-linux-musl ;;
  *) printf '%s\n' 'Unsupported target architecture.' >&2; exit 1 ;;
esac
scout_bundle=$(mktemp -d)
mkdir "$scout_bundle/app" "$scout_bundle/native"
git archive 4f6268c | tar -xf - -C "$scout_bundle/app"
git rev-parse 4f6268c > "$scout_bundle/app/SCOUT_RELEASE"
cp -a deploy "$scout_bundle/app/"
npm pack --ignore-scripts --silent --registry https://registry.npmjs.org \
  --pack-destination "$scout_bundle/native" "@openai/codex@0.177.0-linux-$scout_pkg"
tar -xzf "$scout_bundle/native/openai-codex-0.177.0-linux-$scout_pkg.tgz" \
  -C "$scout_bundle/native" --strip-components=4 \
  "package/vendor/$scout_triplet/bin/codex" \
  "package/vendor/$scout_triplet/bin/codex-code-mode-host"
tar -cf - -C "$scout_bundle" app native/codex native/codex-code-mode-host | \
  ssh "$scout_target" 'umask 077; mkdir -m 700 "$HOME/scout-deploy" && tar -xf - -C "$HOME/scout-deploy"'
```

If the staging directory already exists, choose a fresh one before copying. The transfer contains release files only. Keep runtime data and credentials on their separate paths.

## 3. Prepare the service account and install

These commands run on the VPS under the existing administrator account. Review the package plan first. On Ubuntu with Python 3.12 packages available, install any missing prerequisites with `apt-get`. If the system Python is older, install a supported Python alongside it under a path readable by the service, such as a managed Python under `/opt/scout/python`, and use its absolute interpreter path for the venv. [Installing a side-by-side Python with uv](https://docs.astral.sh/uv/guides/install-python/)

```sh
sudo apt-get -s install --no-install-recommends python3.12-venv bubblewrap ca-certificates
# After reviewing the proposed package changes
sudo env NEEDRESTART_SUSPEND=1 apt-get install --no-remove --no-install-recommends python3.12-venv bubblewrap ca-certificates
```

Check for existing `scout` accounts, Scout unit files, and release paths before using the initial installation commands below. Reuse only a dedicated, unprivileged account you have identified. The standard Scout paths should be new for this installation.

```sh
if ! getent passwd scout >/dev/null; then
  sudo adduser --system --group --no-create-home --home /var/lib/scout --shell /usr/sbin/nologin scout
fi
id scout
sudo install -d -o scout -g scout -m 0700 /var/lib/scout /var/lib/scout/state \
  /var/lib/scout/telegram /var/lib/scout/codex /var/lib/scout/backups
sudo install -d -m 0700 /etc/scout /etc/scout/credentials
sudo test ! -e /opt/scout/app && sudo test ! -e /opt/scout/venv
```

Continue only if those paths are clear. Install the release, then verify the native binary version. These commands install applications under `/opt/scout`.

```sh
scout_stage="$HOME/scout-deploy"
sudo install -d -m 0755 /opt/scout/app /opt/scout/codex/bin
sudo cp -R "$scout_stage/app/." /opt/scout/app/
sudo chmod -R go-w /opt/scout/app
sudo install -m 0755 "$scout_stage/native/codex" "$scout_stage/native/codex-code-mode-host" /opt/scout/codex/bin/
sudo /usr/bin/python3.12 -m venv /opt/scout/venv
sudo /opt/scout/venv/bin/python -m pip install '/opt/scout/app[bot]'
sudo /opt/scout/venv/bin/python -m pip check
sudo -u scout -H /opt/scout/codex/bin/codex --version
```

Install the service units, timers, common drop-in and Scout-specific journal configuration. If one of the named units or configuration files already exists, compare it before replacing it.

```sh
scout_units=/opt/scout/app/deploy/systemd
sudo install -m 0644 "$scout_units"/*.service "$scout_units"/*.timer /etc/systemd/system/
sudo install -D -m 0644 "$scout_units"/scout-.service.d/10-runtime.conf \
  /etc/systemd/system/scout-.service.d/10-runtime.conf
sudo install -D -m 0644 /opt/scout/app/deploy/journald-scout.conf \
  /etc/systemd/journald@scout.conf.d/10-retention.conf
sudo systemd-analyze verify /etc/systemd/system/scout-{collector,bot,editorial,research,codex-check,backup,disk-check,codex-allowance}.service \
  /etc/systemd/system/scout-{backup,disk-check,codex-allowance}.timer
sudo systemctl daemon-reload
sudo systemctl enable --now scout-disk-check.timer
```

Use a Bash shell for commands with brace expansion. The Scout services have separate capped restart attempts, private state paths and credentials, and a soft memory limit on each AI worker. The timer uses a standalone SQLite backup taken online from the WAL database. A snapshot is checked before it can replace a retention slot. The last seven scheduled snapshots stay in the private backup directory. A separately named snapshot stays outside scheduled pruning. Journald handles Scout's log rotation inside its own namespace. [systemd credentials and service isolation](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html) · [Namespaced journal limits](https://www.freedesktop.org/software/systemd/man/latest/journald.conf.html)

The disk timer checks available space on `/` hourly and logs a warning at or below 500 MiB. Use `sudo journalctl --namespace=scout -u scout-disk-check.service -p warning` to view warnings.

The Codex allowance timer is available for the [approved seven-day pilot](continuous-pilot.md) and starts disabled. Its service requires the same root gate as the AI workers and an explicit `scout ops` setting before it can release a usage hold.

For a wheel-based pilot, run the installed `scout` entry point. If a one-off worker needs an inline Python wrapper, use `/opt/scout/venv/bin/python -I -B -c …`. The common service drop-in sets `WorkingDirectory=/opt/scout/app`, and plain `python -c` can import an older source checkout from that directory. In the wrapper process, verify that `scout.intelligent_research` and `scout.investigation_store` resolve to the venv's installed package and that their bytes match the approved wheel before starting the worker. A release marker or a check from a different working directory cannot establish what the wrapper imported.

## 4. Restore the current database and verify v2

At the coordinated cutover, pause the old Scout producers before taking the final snapshot. Avoid two collectors against the same session or two bot pollers with the same token. Keep the original database for rollback. On the current host, use the online snapshot utility and transfer the resulting file over the existing SSH connection.

```sh
install -d -m 0700 data/vps-transfer
uv run --no-project python deploy/snapshot.py data/scout.sqlite3 data/vps-transfer --name scout-migration.sqlite3
scp data/vps-transfer/scout-migration.sqlite3 "$scout_target:scout-deploy/"
```

On the VPS, restore into an empty Scout state directory. If it already contains a database or SQLite sidecars, stop and inspect the prior state.

```sh
sudo test ! -e /var/lib/scout/state/scout.sqlite3 && \
  sudo install -o scout -g scout -m 0600 "$HOME/scout-deploy/scout-migration.sqlite3" /var/lib/scout/state/scout.sqlite3
scoutctl() {
  sudo -u scout -H env SCOUT_DATA_DIR=/var/lib/scout/state /opt/scout/venv/bin/scout "$@"
}
scoutctl ai disable
scoutctl research disable
scoutctl research configure --auto off
scoutctl ai memory status
scoutctl ai status
scoutctl research status
```

Confirm active profile `2` and compare archive and pilot counts with the source. The raw archive and private review exports belong in separate protected storage if you need them on the VPS. Their staged editorial state is already in SQLite. Treat the transferred database as sensitive content and keep any staging copy private.

## 5. Operator sign-in and service start

In a trusted VPS terminal, run the following in Bash. Enter existing Telegram API credentials, bot token and comma-separated authorized numeric user IDs at the prompts. The input is suppressed and values go to root-owned credential files. If a credential is already provisioned, keep it and skip that name. Keep these values, Telegram codes and passwords out of chat.

```sh
set +x
sudo -v
for name in telegram-api-id telegram-api-hash bot-token bot-user-ids; do
  if sudo -n test -e "/etc/scout/credentials/$name"; then continue; fi
  read -r -s -p "$name: " scout_value
  printf '\n'
  test -n "$scout_value" || break
  printf '%s\n' "$scout_value" | sudo -n sh -c 'umask 077; set -C; cat > "/etc/scout/credentials/$1"' sh "$name"
  unset scout_value
done
```

Authorize the collector in an interactive SSH terminal. This loads only the collector credentials.

```sh
sudo systemd-run --pty --collect --uid=scout --gid=scout \
  -p UMask=0077 -p NoNewPrivileges=yes \
  -p LoadCredential=telegram-api-id:/etc/scout/credentials/telegram-api-id \
  -p LoadCredential=telegram-api-hash:/etc/scout/credentials/telegram-api-hash \
  --setenv=SCOUT_DATA_DIR=/var/lib/scout/state \
  --setenv=SCOUT_TELEGRAM_SESSION_PATH=/var/lib/scout/telegram/scout.session \
  /bin/sh /opt/scout/app/deploy/with-credentials.sh collector auth
```

For Codex, enable device-code login in the ChatGPT account or workspace settings if required. Complete login in your browser using the link and code from your own terminal. The protected file store lets Scout mount the cache read-only. Renew it as the same service account outside the worker.

```sh
sudo -u scout -H env CODEX_HOME=/var/lib/scout/codex /bin/sh -c \
  'umask 077; exec /opt/scout/codex/bin/codex -c "cli_auth_credentials_store=\"file\"" login --device-auth'
sudo systemctl start scout-codex-check.service
sudo journalctl --namespace=scout -u scout-codex-check.service -n 15 --no-pager
```

If device-code login is unavailable, use Codex's documented SSH loopback callback with `ssh -L 127.0.0.1:1455:127.0.0.1:1455` and run the same file-store login without `--device-auth` in that session. Complete browser approval locally. The SSH tunnel uses the existing connection. The standalone check uses the deployed sandbox policy and sends no inference. A successful sign-in check establishes credential availability. Confirm account allowance separately before a live pilot. [Codex headless authentication](https://learn.chatgpt.com/docs/auth#login-on-headless-devices) · [Codex usage limits](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits)

On the EC2 host, OpenAI's public OAuth discovery URL returned HTTP 200 and an unauthenticated request to the device login page returned HTTP 530. Start with the device-code flow and open the printed page on your local device. If the flow fails, use the documented SSH callback and record the error without including a login code or token.

After the old collectors and bot pollers are stopped, start the VPS collector, bot and backup timer.

```sh
sudo systemctl enable --now scout-collector.service scout-bot.service scout-backup.timer
sudo systemctl start scout-backup.service
sudo systemctl is-active scout-collector.service scout-bot.service scout-backup.timer
sudo journalctl --namespace=scout -u scout-collector.service -u scout-bot.service -n 30 --no-pager
scoutctl sources list
```

Keep both AI worker services disabled and `/etc/scout/allow-live-ai` absent until the operator confirms capacity and source permissions. Enabling AI later requires that root-managed file in addition to the relevant database switches. Use the [limited authorized-source pilot](limited-pilot.md) to set budgets and choose eligible inputs before that step.

## 6. Acceptance and rollback

1. In a controlled synthetic channel, stop the VPS collector, add one synthetic post, then start the collector. Confirm it catches up. Restart it again and confirm the source count stays flat. Try the bot's Health and Recent Posts views in the authorized private chat.
2. With live AI disabled, run the restart drill below. It seeds unfinished reservations, starts fresh worker processes twice, and verifies one result or report per job. Both workers in the drill use a disposable database and providers that require no network.
3. Confirm a scheduled or manual snapshot exists with mode 0600 and passes `PRAGMA quick_check`. Restore a copy to a private disposable data directory, check profile and queue counts, and leave the active database in place. Store an encrypted off-host copy using an existing backup location if recovery from host or volume loss is needed.
4. Compare service states, free memory and disk before and during the test. If Scout needs to be paused, stop its collector, bot and workers. The prior source database and release remain available for an explicit cutback. Prevent concurrent pollers during the switch.

```sh
scout_drill=$(sudo -u scout mktemp -d /var/lib/scout/restart-drill-XXXXXXXX)
sudo -u scout /opt/scout/venv/bin/python /opt/scout/app/deploy/restart-check.py seed "$scout_drill"
for cycle in 1 2; do
  sudo systemd-run --wait --pipe --collect --uid=scout --gid=scout \
    --unit="deployment-drill-scout-editorial-$$-$cycle" -p PrivateNetwork=yes -p UMask=0077 \
    --setenv="SCOUT_DATA_DIR=$scout_drill" \
    /opt/scout/venv/bin/scout ai worker --provider mock --once
  sudo systemd-run --wait --pipe --collect --uid=scout --gid=scout \
    --unit="deployment-drill-scout-research-$$-$cycle" -p PrivateNetwork=yes -p UMask=0077 \
    --setenv="SCOUT_DATA_DIR=$scout_drill" \
    /opt/scout/venv/bin/scout research worker --search off --once
done
sudo -u scout /opt/scout/venv/bin/python /opt/scout/app/deploy/restart-check.py verify "$scout_drill"
```

## 7. Operational test results

On 2026-12-11, the EC2 deployment used Ubuntu 26.04.1, Python 3.14.4, Bubblewrap 0.11.1 and Codex 0.177.0. The final database comparison matched all local tables before cutover. The VPS retained profile v2, 84 archived examples, 19 editorial results and 14 investigation reports. The local poller stopped before VPS polling began. Telegram collector authorization, Bot API identity validation and the isolated Codex ChatGPT sign-in check passed. The Codex check issued no inference request.

The collector followed only the operator-controlled test channel. A date-bounded backfill stored two historical posts. Retrying the original request reused its job, and replaying the history left the count at two. The live post reached SQLite while the history checkpoint was still at the pre-test value. Startup reconciliation recovered a second post that was published while the collector was offline. A further restart preserved all four unique rows and the recovered checkpoint. The private snapshot contained all four posts and passed SQLite integrity and foreign-key checks. Both synthetic AI workers also recovered interrupted reservations in an earlier offline drill. All 134 automated tests passed.

After the operational checks, the bot used about 183 MiB of cgroup memory and the collector about 57 MiB. The host had about 2.65 GiB of available RAM and 1.31 GiB of free root disk. The collector, bot and backup timer were enabled. Both AI workers and their processing switches were disabled pending source-permission and provider-capacity checks.

Phase 7.1 was deployed as `phase-7.1-3e1fa02ce0df`. The previous application and virtual environment are retained under `/opt/scout/rollback/pre-phase71-release`. Before replacing the application, Scout created a protected snapshot. Migration checks compared the previous database tables with the upgraded database and confirmed profile v2. Install or regenerate Python entry points at their final virtual-environment path. A launcher generated inside a staged virtual environment retains that environment's absolute path after a directory move. The release also verifies that `scout ops` runs without Telegram credentials.

The private bot delivered stored investigation 15 through the new recommendations outbox. Replaying it after restarting the bot preserved one sent record and the original timestamp. The prior recommendation preference was restored. Both AI units and the allowance timer stayed disabled. [Pilot scope and current limits](continuous-pilot.md)

## 8. Phase 7.2 upgrade

The wheel builds offline with `uv build --offline --wheel --out-dir data/phase72`. The prepared EC2 bundle contains the wheel, the feed unit, operator documentation and a SHA-256 manifest. A rehearsal used that wheel to migrate a disposable copy of the current EC2 database and compare all 58 existing logical tables. It preserved profile v2, passed SQLite integrity and foreign-key checks, and ran the new feed entry point on that copy with networking disabled. A separate systemd rehearsal stopped a process after its synthetic shared reservation and verified that the next process recorded it as interrupted and kept it charged against the daily budget. Both root gate files remained absent. [Feed and shared-limit procedure](feeds.md)

Once rollout is approved, verify the wheel checksum, confirm the AI and feed gates are closed, and make a protected pre-upgrade snapshot. Preserve the current release and virtual environment for rollback. Stop the Scout collector and bot briefly, install the wheel using `/opt/scout/venv/bin/python -m pip install --no-index --no-deps --force-reinstall WHEEL`, then verify the `scout` entry point at its final path. Install `scout-feeds.service` with the existing common drop-in and run `systemd-analyze verify` before reloading units. Keep the feed unit disabled until exact source approvals are on record.

Run `scout ops status` and `scout feeds list` as `scout` against the live state, verify profile v2, queue counts and the latest protected backup, then restart the collector and bot only. Compare their health with the preflight. Keep the AI workers and allowance timer disabled during rollout. If the migration cannot pass validation, restore the prior release and verify state before resuming. If Phase 7.2 has already acquired real feed data, preserve that database separately before restoring a pre-upgrade copy.

EC2 deployed `phase-7.2-d9ce81384e8e` on December 11, 2026. Migration checks matched every row in the 58 prior logical tables before applying the provisional operational settings. SQLite integrity and foreign-key checks passed, profile v2 remained active, and protected pre-upgrade and post-upgrade snapshots were verified. The prior release is retained under `/opt/scout/rollback/pre-phase72-release`.

The collector reconnected, the bot stayed active, and the backup and 500 MiB disk-warning timers remained active. The provisioned limits are 30 admissions per UTC day, 30 queued editorial jobs, 10 posts per editorial batch, five research attempts per UTC day, five queued investigations, and 15 shared Codex calls per UTC day with one active call. The recovery setting is staged. The allowance timer, both AI workers and the feed unit are disabled, both root gates are absent, and there are no registered feeds. The old usage records remain in their original tables. The shared call ledger starts with Phase 7.2 reservations. The pilot clock and a live included-allowance check are pending approval.

## 9. Configurable daily limits

EC2 deployed `phase-8-daily-limits-4e76d281cd63` on December 12, 2026. The private bot's **Daily limits** menu edits the persistent UTC caps. Production now admits up to 200 candidates daily. The shared Codex-call, editorial-only call, and investigation-attempt caps were cleared. The pending editorial and investigation queue limits remain 30 and 5. The existing evidence-request cap, single-call Codex lock, allowance-based suspension and recovery, and source permissions still apply.

The pre-upgrade snapshot `pre-daily-limits-20261212T071250Z.sqlite3` passed integrity checks. The deployment compared 70 tables and verified profile v2. The previous release is in `/opt/scout/rollback/pre-daily-limits`. All 160 automated tests passed. The collector and bot restarted, and the backups and disk warning remained active. Live AI and feed intake stayed disabled during validation.

## 10. X credential allocations

EC2 deployed `phase-8-x-allocation-5f863a1286cf` on December 12, 2026. The rollout snapshot `pre-x-allocation-20261212T094809Z.sqlite3` passed integrity checks, and all rows in the 70 prior tables matched before applying the new allocation settings. The previous release is in `/opt/scout/rollback/pre-x-allocation`. The collector and bot resumed, and all 165 regression tests passed.

The `personal-free` allocation for X source 1 has a 20-credit UTC daily budget, with two credits set aside for external usage and one each for backfills and retries. The `delegated-paid` label is staged at the same reported allowance. It is pending activation. X source monitoring is off and the new reservation ledger is empty. The rollout did not load credentials or make X requests. [X allocation and quota controls](x-collection.md#free-and-delegated-paid-allocations)

## 11. Final multi-platform validation

The X candidate passed a bounded Free-key pagination and replay test for `@ai_ba_reza` in a disposable state directory. The migration rehearsal used an in-memory snapshot of the production database. All 79 existing tables kept their rows, SQLite integrity passed, and there were zero foreign key violations. The candidate was not installed as the production collector. [X test results](x-collection.md#free-pilot-and-recurring-collection)

The running Telegram observer recorded three new `@ai_pro_center` posts ahead of the history checkpoint. The history checkpoint subsequently caught up. The active 24-hour test retained its scheduled cutoff, and raw and per-source alerts stayed off. Five private bot integration tests passed against the deployed application using synthetic Bot API updates and temporary state, including Telegram source selection, X add, enable, disable, remove, allocation, interval changes, and daily limit controls.

Production settings confirmed 200 daily candidate admissions. The optional shared Codex, editorial-call, and investigation-attempt daily caps were off. The 15-request evidence cap and queue limits of 30 editorial and 5 research jobs remained in place. Codex still runs serially when enabled and remains subject to provider allowance. Both AI workers and their database switches were off, and the X, feed, and live-AI gate files were absent.

## 12. X collector deployment

EC2 deployed `phase-8-x-collector-c03c04975adf` on December 12, 2026. The cutover compared all 79 existing tables against the protected snapshot and verified SQLite integrity and foreign keys. The rollback package is under `/opt/scout/rollback/pre-x-collector-20261212T151248Z`. The protected database snapshot is `/var/lib/scout/backups/pre-x-collector-20261212T151248Z.sqlite3`.

`scout-x.service` was installed disabled. Its only credential mapping is `personal-free/primary`, backed by the existing root-protected Free key. The X gate remains absent, source 1 is assigned to `personal-free` with monitoring off, and recurring source authorization has not been recorded. The paid account and AI workers remain inactive. The cutover made no X requests.

## Activation checklist

1. **Source permissions.** Record the approved sources, collection purpose, and retention window. Confirm recurring use and edit/deletion handling for the exact X source. Extend Telegram monitoring beyond its temporary window only under the approved collection scope. [X collection evaluation](x-collection.md) · [Telegram terms](https://telegram.org/tos/content-licensing)
2. **Credential and quota.** Keep X source 1 assigned to `personal-free`. Verify the remaining Free credits and reset time in the provider dashboard, which accounts for validation and other clients. Keep the delegated paid account inactive until the provider and account owner permit its use and the included credits, reset window, and overage terms are confirmed. Store keys through protected systemd credentials. [Superpowers account dashboard](https://superpowers.social/account)
3. **Collection.** Set the interval and request monitoring in the bot. After approval, register the X retention window on EC2, then open the X gate and start the service. Check source status before requesting a bounded backfill. [X operator commands](x-collection.md#free-pilot-and-recurring-collection)
4. **AI processing.** Review pending jobs and the active editorial profile. Approve the exact eligible inputs and their downstream use. Confirm included Codex capacity in **Settings → Usage** and verify the configured spending controls before opening `/etc/scout/allow-live-ai` and starting the approved workers. Use the bot's separate **AI editorial** and **Investigations** switches. Keep third-party Telegram and X content collection-only pending documented downstream authorization. [Pilot runbook](continuous-pilot.md#readiness-checks-and-activation-gates) · [Codex usage limits](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits)

## Telegram bot controls

Open the authorized private chat and send `/menu` or `/start`.

| Task | Menu or command |
| --- | --- |
| Add a Telegram channel | **Sources → Add joined channel**, then select the channel, or use `/source_add telegram @ai_pro_center`. The collector account must already be joined. |
| Manage a Telegram channel | **Sources → Telegram channels → channel**. Tap **Enable**, **Disable**, **Backfill**, or **Remove**. Per-channel post notifications are also on this screen. The main menu's **Pause collection** and **Resume collection** control Telegram collection. Telegram live updates and its service-level history reconciliation interval are managed by the collector. |
| Add or manage an X source | Send `/source_add x @HANDLE 21600`, or open **Sources → X accounts → account** for an existing source. Tap **Request monitoring** or **Disable monitoring preference**. **Remove → Remove account** removes the source, clears its assignment, and purges its stored X posts. |
| Set an X polling interval | Send `/x_interval 1 21600` for `@ai_ba_reza` every six hours. The detail page shows the source ID and saved interval. The allowed range is 900–604800 seconds. |
| Assign a credential account | Send `/x_allocate 1 personal-free` or `/x_allocate 1 off` to clear the allocation. Pass only the account label. |
| Manage RSS or Atom | Open **RSS and Atom feeds**, or use `/feed_add HTTPS_URL [SECONDS]` to register a feed. An authorized feed's detail screen has **Enable** and **Disable**. |
| Manage AI | **AI editorial → Enable** or **Disable** controls editorial processing. **Investigations → Enable** or **Disable** controls investigation processing. The switches require their EC2 workers and live-AI gate for processing. **AI editorial → Usage** and **Daily limits** show usage and limits. |
| Manage recommendation notifications | **Recommendation alerts → Turn on** or **Turn off**. This setting is per user. The page shows sent, pending, and unconfirmed deliveries. |
