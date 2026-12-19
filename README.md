# Reel Saver (free, GitHub Actions + Airtable)

Send an Instagram reel link to your Telegram bot. Within about 10 minutes, GitHub runs a job that
transcribes the audio (Hindi/English/Hinglish) and picks a category, both using Groq's free tier,
saves a row in Airtable, and replies in Telegram. Read it later on phone, tablet or computer
via Airtable.

## Secrets (GitHub repo -> Settings -> Secrets and variables -> Actions)
- `TELEGRAM_BOT_TOKEN` from @BotFather
- `ALLOWED_USER_ID` your Telegram user id (found on first run)
- `GROQ_API_KEY` from console.groq.com
- `AIRTABLE_TOKEN` Airtable personal access token
- `AIRTABLE_BASE_ID` starts with `app`
- `INSTAGRAM_COOKIES` optional

## Airtable table
Table name `Reels` with these fields (names must match exactly):
`Name` (single line text, first field), `Category` (single line text), `URL` (URL),
`Summary` (long text), `Tags` (multiple select), `Transcript` (long text).
Token scopes: `data.records:read` and `data.records:write`, with access to your base.

## Files
`batch.py`, `requirements.txt`, `README.md`, `.github/workflows/reels.yml`

## Notes
- Public repo keeps GitHub Actions free. Keys live in Secrets, not in the code.
- Scheduled runs pause after 60 days without repo activity; re-enable in the Actions tab.
- Reels with only music and no speech reply "No speech found".
