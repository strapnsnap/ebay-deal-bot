# eBay Deal Bot (used football gear → Discord)

Checks eBay every few minutes for new used cleats and helmets that match your
rules, then posts each deal to a Discord channel with the photo, price,
shipping, total, condition, and a link.

Setup takes about 30 minutes, once.

---

## 1. Get eBay API keys (free)

1. Go to **developer.ebay.com**, sign in with your eBay account, and join the Developer Program.
2. Open **Application Keys** and create a **Production** keyset.
3. eBay will ask about **Marketplace Account Deletion** notifications before turning
   the keys on. Choose the option to **opt out / apply for exemption** and say you
   don't store eBay user data. That's true: this bot only saves listing IDs.
4. Copy the **App ID (Client ID)** and **Cert ID (Client Secret)**.

## 2. Make a Discord webhook

1. In your Discord server, create a channel such as `#deals`.
2. **Edit Channel → Integrations → Webhooks → New Webhook**, then **Copy Webhook URL**.
3. On your phone, set that channel's notifications to **All Messages**.

Keep the webhook URL and the eBay keys private. Anyone who has them can post as your bot.

## 3. Choose where it runs

### Option A: free and always on (GitHub Actions)

1. Make a **public** GitHub repo and upload everything in this folder, including
   the hidden `.github` folder. Public repos get unlimited free Actions minutes.
   Private repos run out at 2,000 minutes a month, which a 10-minute schedule exceeds.
   Your keys stay private either way because they live in Secrets, not in the files.
2. In the repo, go to **Settings → Secrets and variables → Actions → New repository secret**
   and add three secrets: `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET`, `DISCORD_WEBHOOK_URL`.
3. Open the **Actions** tab, enable workflows, click **eBay deal bot → Run workflow** once.
   After that, it runs every 10 minutes by itself.

GitHub sometimes delays scheduled runs by 5–15 minutes when it's busy. For faster
alerts, use Option B.

### Option B: on your own computer or a $5/month server (fastest)

```bash
pip install -r requirements.txt
export EBAY_CLIENT_ID="..."
export EBAY_CLIENT_SECRET="..."
export DISCORD_WEBHOOK_URL="..."
python deal_bot.py --test   # sends a test message to Discord
python deal_bot.py          # runs forever, checking every 5 minutes
```

On Windows, use `set NAME=value` instead of `export`. A laptop only checks while it's
awake; a cheap cloud server (DigitalOcean, Hetzner, etc.) runs around the clock.

---

## Tuning what you get alerted about

Everything is in **`config.toml`**. Edits apply on the next check.

- **`sizes`**: an alert only fires if one of your sizes appears in the title.
  Turn it off for a search with `check_sizes = false` (already off for lots and helmets).
- **`max_total`**: price + shipping cap. The most important setting for finding real deals.
- **`exclude_words`**: titles with these whole words are skipped ("box only", "youth", etc.).
- **`must_include_any`**: only alert if the title has at least one of these words.
- **Add a search**: copy a `[[search]]` block and change `name`, `query`, and prices.
- **Pause a search**: add `enabled = false`.

The first run only remembers what's already listed, so you don't get flooded.
Alerts start with listings posted after that.

If alerts are too noisy, lower `max_total` or add exclude words. If they're too quiet,
raise `max_total`, add sizes, or add searches with looser wording.
