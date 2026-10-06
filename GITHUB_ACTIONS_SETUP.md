# GitHub Actions deployment

This deployment checks the university news page every 90 minutes. It stores only
the notification state in the private repository. Telegram credentials and the
authenticated browser session stay in GitHub Actions secrets.

## Required secrets

Create these repository secrets under **Settings > Secrets and variables > Actions**:

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
- `TELEGRAM_EXTRA_CHAT_IDS` (optional)
- `BROWSER_STATE_BASE64`

To produce the value for `BROWSER_STATE_BASE64` in PowerShell:

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes("storage_state.json")) | Set-Clipboard
```

Paste the clipboard value into the `BROWSER_STATE_BASE64` secret. Do not commit
`.env` or `storage_state.json`.

## Running a first test

Open the repository's **Actions** tab, select **University news check**, choose
**Run workflow**, and inspect its log. If Cloudflare rejects GitHub's network,
the bot will send the configured error alert to Telegram and the workflow log
will show the same reason.
