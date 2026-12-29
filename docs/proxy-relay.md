# Proxy channel relay

The relay runs alongside Scout on the same VPS. Each eligible new proxy source post triggers a publication with all distinct valid links from that source post. The relay pairs them with an approved Telegram share and its eligible attachments. It displays the links as `Proxy 1`, `Proxy 2`, and so on, followed by the public destination handle. It removes configured source-channel references and regularizes decorative quotation marks around Persian and English publisher names. The relay requires joined source channels and posting rights in the destination. A five-minute reconciliation check recovers still-visible qualifying posts after a missed update or restart. Continuous monitoring starts with new proxy posts on its first activation.

It reads the latest 30 messages per source by default. A proxy is eligible for 12 hours, and a Telegram post shared by an X-content channel is eligible for 48 hours. Telegram reactions rank the shares. Positive reactions count more than neutral ones, and clearly negative reactions lower the score. Recency breaks ties. Optional keyword phrases narrow eligibility. The relay skips posts with common promotional wording, unrelated external links or off-channel tags in the footer, and promotional link buttons. It waits when either part of the digest is missing. [Telegram proxy link formats](https://core.telegram.org/api/links#mtproxy-links)

The relay requests history and publishes through Telegram. Selection uses local text and reaction rules. Telegram-hosted photos and regular videos are reused by file reference. A share with disabled, unsupported, or unavailable attachments is skipped as a whole, including albums that contain such attachments. Confirm reuse permission before enabling `include_photos` or `include_videos`. Long editorial text is clipped to Telegram's message or caption limit. A proxy list that exceeds a Telegram message limit continues in additional messages. [Telegram file API](https://core.telegram.org/api/files#sending-files) · [Telegram content licensing](https://telegram.org/tos/content-licensing)

## Configure

Run commands from the Scout checkout with its Python environment active, or from `/opt/scout-proxy-relay` on the VPS. Use `--state-dir` before the command. The local default is `data/proxy-relay`, with the configuration in that directory. Use authorized Telegram application credentials. Locally supply `SCOUT_TELEGRAM_API_ID` and `SCOUT_TELEGRAM_API_HASH` in the environment. On the VPS, the service reads systemd credentials from `/etc/proxy-relay`.

1. Run `python -m proxy_relay auth` in a trusted terminal and sign in to the account you intend to use. This creates a separate relay session. Join the approved channels and set destination posting rights in Telegram.
2. Run `python -m proxy_relay channels @your_source @your_destination` to map public usernames to stable positive numeric IDs. For a private channel, use its numeric ID if you already know it. A private `https://t.me/c/CHANNEL_ID/MESSAGE_ID` link from Telegram contains that ID.
3. Copy [the sample configuration](../proxy_relay/config.example.json) to `config.json` in the relay state directory and enter the source and destination IDs. Leave `publish_enabled` false initially. `validate` checks the configuration offline. `check` verifies membership and destination rights and prints eligible link counts without sending.
4. Set `publish_enabled` true when ready. `run --latest` publishes at most one recent eligible pair as an initial check. `monitor` listens for new posts, and `status` shows recent delivery counts. On the VPS, enable the service to monitor continuously.

## Install on the current Scout VPS

Transfer only the Python source files in `proxy_relay/`, the sample configuration, and [the service](../deploy/systemd/proxy-relay.service). Use the existing authorized SSH access. The service uses Scout's installed Python environment at `/opt/scout/venv` for Telethon and the shared Telegram adapter.

On the VPS, from the directory containing the staged files, install the relay as a separate service. Run `useradd` only for the first installation.

```sh
sudo useradd --system --home-dir /var/lib/proxy-relay --shell /usr/sbin/nologin --user-group proxy-relay
sudo install -d -m 0755 /opt/scout-proxy-relay /opt/scout-proxy-relay/proxy_relay
sudo install -m 0644 proxy_relay/*.py /opt/scout-proxy-relay/proxy_relay/
sudo install -m 0644 proxy_relay/config.example.json /opt/scout-proxy-relay/
sudo install -d -m 0700 -o proxy-relay -g proxy-relay /var/lib/proxy-relay
sudo install -d -m 0700 /etc/proxy-relay
sudo install -m 0644 deploy/systemd/proxy-relay.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/proxy-relay.service
sudo systemctl daemon-reload
```

Provision the authorized application API ID and hash as root-owned mode `0600` files named `telegram-api-id` and `telegram-api-hash` under `/etc/proxy-relay`. Use the account's interactive sign-in in a trusted VPS terminal. The transient unit runs commands with the relay identity and the service's credential paths. `relay auth` will ask for the phone number, code, and two-step verification password as needed.

```sh
relay() {
  sudo systemd-run --pty --wait --collect --uid=proxy-relay --gid=proxy-relay \
    --working-directory=/opt/scout-proxy-relay \
    -p LoadCredential=telegram-api-id:/etc/proxy-relay/telegram-api-id \
    -p LoadCredential=telegram-api-hash:/etc/proxy-relay/telegram-api-hash \
    /opt/scout/venv/bin/python -m proxy_relay --state-dir /var/lib/proxy-relay "$@"
}

relay auth
relay channels @your_source @your_destination
sudo install -m 0600 -o proxy-relay -g proxy-relay \
  /opt/scout-proxy-relay/config.example.json /var/lib/proxy-relay/config.json
sudoedit /var/lib/proxy-relay/config.json
relay validate
relay check
```

After a successful check, set `publish_enabled` true and enable the service.

```sh
sudo systemctl enable --now proxy-relay.service
sudo journalctl -u proxy-relay.service -n 20 --no-pager
relay status
```

Restart the service after changing its configuration. To pause, run `sudo systemctl stop proxy-relay.service`. Use `disable --now` to also prevent startup after a reboot. Keep `/var/lib/proxy-relay` private. The SQLite state retains delivery status, source message IDs, and content fingerprints for 30 days. The relay deduplicates each source message and the selected Telegram share. A proxy link can appear in more than one source message. Reservations protect against replay after a crash or uncertain send result. Inspect the destination if a delivery remains unconfirmed. The relay persists Telegram flood waits and retries an explicitly rejected first send after the wait.
