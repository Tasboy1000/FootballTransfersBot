# Football Transfers Telegram bot

This standalone Python bot reads football-news RSS/Atom feeds, fetches each
candidate's full article page, and asks DeepSeek (DeepSeek V4.1 Flash, API model
`deepseek-flash`) to filter non-news, remove promotional text, summarize the
story, and compare it with posts from the previous 24 hours. It then publishes at
most one new story per run as a Telegram photo post with a headline and
summary. When a simple fan question genuinely fits the story, DeepSeek also
adds an optional Telegram poll to boost engagement; most posts have no poll.

## Set up a dedicated GitHub repository

The GitHub repository currently linked to this workspace is an Android app.
Keep this bot in a separate repository rather than adding its workflow to that
app.

1. Create a new GitHub repository and add this project's files.
2. Create a Telegram bot with BotFather, add it as an administrator to your
   channel with permission to post, and note the bot token and channel ID.
3. Add these repository **Actions secrets** under **Settings → Secrets and
   variables → Actions**:

   - `TELEGRAM_BOT_TOKEN`: the token from BotFather.
   - `TELEGRAM_CHANNEL_ID`: the channel username (for example `@yourchannel`)
     or numeric channel ID.
   - `DEEPSEEK_API_KEY`: your DeepSeek API key.
   - `RSS_FEEDS`: a JSON array of public feed URLs on one line, for example
     `["https://www.caughtoffside.com/feed/","https://talksport.com/football/feed/","https://football-italia.net/feed/"]`.

4. In **Settings → Actions → General → Workflow permissions**, select **Read
   and write permissions**. The workflow needs **contents: write** to save
   deduplication history.
5. Enable Actions, then run **Football news bot → Run workflow** once to test
   the configuration. The scheduled job runs every 5 minutes thereafter.

The workflow stores only seen story identifiers, titles, summaries, statuses,
and expiry timestamps in `data/history.json`. Entries expire after 24 hours and
are removed on the next run. This file is committed by the workflow so the
history survives between GitHub-hosted runners.

## Run locally

Copy the template and fill in your own values:

```sh
cp .env.example .env
```

`.env` is gitignored, so your credentials are never committed. The bot loads it
automatically and does not override variables already present in the shell.
Use Python 3.10+ and run:

```sh
python bot.py
```

GitHub Actions ignores `.env`; add the same four names as repository secrets
instead.

Run the focused tests with:

```sh
python -m unittest discover -s tests
```

The script skips feed items older than 48 hours, checks up to 30 new items per
run, and publishes at most one story per run. It uses DeepSeek V4.1 Flash with
thinking mode disabled for fast, low-cost summaries and retries once if the API
returns unusable JSON.

For every candidate it fetches the article page to recover the full story text
and a high-quality image when the RSS feed is truncated. A post is **never**
published without an image; items with no usable image are skipped and recorded
so they are not retried for 24 hours. Promotional lines (app downloads,
subscriptions, newsletters and calls to action) are stripped, and betting tips,
TV schedules, how/where-to-watch pieces, quizzes, giveaways and women's football
content, other sports, and near-duplicate headlines are rejected.
The image is downloaded and uploaded to Telegram directly, so hotlink
restrictions on publisher sites do not break the post. Optional polls are
validated (2-10 short options) before sending, and a poll question or idea
already used in the last 24 hours is skipped. A failed poll does not undo an
already-published story. Failed feed or API calls are reported in the workflow
log, and the next 5-minute check continues.

## 24/7 operation and GitHub Actions

The workflow checks for news every 5 minutes. Because GitHub's cron scheduler
can delay new repositories, the job also runs a self-renewing loop: it checks
news every 5 minutes for about 5 hours, queues the next block at the start and
again as a backup at the end, so a transient failure cannot break the chain. This keeps the bot running 24/7 without an external
server or hosting cost. The cron schedule remains as a fallback.

Keep the repository public for free standard-runner minutes. If the repository
is made private, long-running scheduled jobs will consume the account's included
Actions minutes quickly.
