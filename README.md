# CreepToons Comment Watcher

Sweeps the CreepToons Facebook Page every 10 minutes (GitHub Actions) and:

1. Health-checks the Page token
2. Finds reels/posts from the last 7 days without a Page first-comment, and posts one eerie/intriguing discussion hook
3. Replies to user comments (up to 2 Page replies per thread: Turn 1 + 1 final Turn 2 follow-up)
4. Writes all text via Gemini (`gemini-3.5-flash-lite`) in the CreepToons voice

## Secrets (GitHub repo → Settings → Secrets and variables → Actions)

| Secret | Value |
|---|---|
| `FB_PAGE_TOKEN` | CreepToons Page access token |
| `FB_PAGE_ID` | `1170796379455586` |
| `GEMINI_API_KEY` | Google AI Studio API key |

## Variables

| Variable | Purpose |
|---|---|
| `DRY_RUN` | `1` = report only (default while testing), `0` = post for real |
