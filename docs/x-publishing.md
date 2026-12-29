# Manual X publishing from Scout

The private Telegram bot accepts `/x_draft TEXT`, `/x_edit ID TEXT`, and `/x_preview ID`. The preview shows the draft text. Only **Approve and Publish** on the current revision sends a write request. Scout checks the username and pinned numeric ID via `GET /2/users/me` first, then sends the approved plain text to `POST /2/posts`. When X confirms the write, the bot returns the post URL.

Scout saves the dispatch state before sending the write. A repeat click after success returns the existing URL. A transport failure or process interruption after dispatch leaves the draft blocked. Check the account for the exact text before creating a replacement.

## Connect @The_MissAI

1. Sign into the X Developer Console as **@The_MissAI**. Create or select a Native App with user authentication and read/write permissions. Register the exact callback `http://127.0.0.1:8765/callback` and copy the OAuth 2.0 Client ID. The helper requests `tweet.read`, `tweet.write`, and `users.read`. [X Developer Console](https://console.x.com/) · [X OAuth 2.0 authorization code with PKCE](https://docs.x.com/fundamentals/authentication/oauth-2-0/authorization-code)
2. Verify the rates and balance in the console before authorizing the identity lookup. X's public rates list $0.010 for a user read, $0.015 for a post without a URL, and $0.200 for a post with a URL. Each approved publish uses one identity check and one write. [X API pricing](https://docs.x.com/x-api/getting-started/pricing)
3. From an interactive EC2 SSH terminal, have the authorized operator run:

   ```sh
   sudo -u scout /opt/scout/venv/bin/python -I -B -m scout.x_connect \
     --reviewer-id "$(sudo cat /opt/scout/app/drix10-daily/reviewer)" \
     --output /var/lib/scout/state/x-publish/connection.json \
     --approve-metered-identity-read
   ```

4. Open the generated official X authorization URL while signed into **@The_MissAI**. Approve the app, then immediately paste the redirected browser address into the terminal's hidden prompt. The loopback URL has no listening web server. The terminal exchanges the code, verifies the connected account and places the token in a private file. Use the terminal prompt only for the redirect, which contains a short-lived authorization code. Run the helper after each access token expires, using a new protected output file and replacing the old file after verification. This initial connection uses an expiring access token without refresh permission.

The bot reads the protected connection when the reviewer clicks approve. Installing it requires no bot restart. The read-only Superpowers Social credential does not participate in publishing. No X write occurs during connection setup.
