#!/bin/sh
# Adapt systemd credentials to Scout's existing process-local configuration.
set +x
set -eu

read_credential() {
    path=${CREDENTIALS_DIRECTORY:?systemd credentials are required}/$1
    if [ ! -s "$path" ]; then
        printf '%s\n' "Missing Scout credential: $1" >&2
        exit 2
    fi
    cat "$path"
}

case "${1:-}" in
    collector)
        SCOUT_TELEGRAM_API_ID=$(read_credential telegram-api-id)
        SCOUT_TELEGRAM_API_HASH=$(read_credential telegram-api-hash)
        export SCOUT_TELEGRAM_API_ID SCOUT_TELEGRAM_API_HASH
        ;;
    bot)
        SCOUT_BOT_TOKEN=$(read_credential bot-token)
        SCOUT_BOT_USER_IDS=$(read_credential bot-user-ids)
        export SCOUT_BOT_TOKEN SCOUT_BOT_USER_IDS
        ;;
    *) printf '%s\n' 'Select the collector or bot credential set.' >&2; exit 2 ;;
esac
shift
exec /opt/scout/venv/bin/scout "$@"
