# 🚀 Startup Job Agent

A free bot that runs every morning, finds **newly posted** startup jobs, scores each one against **your resume**, and sends you only the new ones that match.

It runs on GitHub Actions, so you don't need a server, a paid API, or an AI key.

## Where it looks

| Source | What it covers |
|---|---|
| **YC companies** (~all currently hiring) | Reads each company's public Ashby, Greenhouse or Lever job board directly. It works out which board each company uses on the first run and remembers it. |
| **Hacker News Jobs** | Jobs that YC startups post on HN |
| **HN "Who is hiring?"** | New comments in this month's thread (thousands of startups post there) |
| **RemoteOK** | Remote jobs, mostly at startups |
| **Remotive** | Remote software, data and devops jobs |

"New" means posted in the last `lookback_days` (2 by default) **and** never sent to you before. The bot keeps a list of what it has already sent in `state/seen.json`, so you never see the same job twice.

## More sources (v2)

- **companies.txt**: about 200 Indian and remote-friendly startups. Add any company as `Name | website`. The bot reads each website, finds its job board and saves it.
- **Job boards it can read:** Ashby, Greenhouse, Lever, Workable, Recruitee, SmartRecruiters and Breezy. It finds them by guessing from the company name and by reading the company's website and careers page.
- **Product Hunt (optional):** create a free token at producthunt.com → API Dashboard (a "Developer Token") and add it as the secret `PRODUCTHUNT_TOKEN`. Startups launched in the last 30 days then get checked too.
- **More free feeds:** Himalayas, Jobicy and WeWorkRemotely are on. Arbeitnow is off because its jobs are mostly Germany-only.
- **AI ranking (optional, free):** get a key at aistudio.google.com and add it as the secret `GEMINI_API_KEY`. Gemini then re-scores the top 90 jobs against your resume.
- **"Maybe" section:** weaker matches (score 45–55) are listed below the main list.
- **Test runs:** Actions → Run workflow → tick "Test run". It prints the results and a debug list, but sends nothing and marks nothing as seen.

## How matching works

1. It reads your resume and picks out your skills (Python, React, AWS, and so on).
2. It scores each job from 0 to 100:
   - **Title** matches one of your `target_roles`: up to +40
   - **Skills** that overlap with your resume: up to +45
   - **Location** you listed, or remote: +10 to +15. Jobs in other places lose 30 points.
   - Asks for more years than `max_years_required`: −25
   - Title has an excluded word (e.g. "senior staff", "director"): dropped
3. Jobs scoring at least `min_score` go into your digest, best matches first, with a line saying why each one matched.

You can change all of this in **`config.yaml`**.

## Setup (about 10 minutes, one time)

1. **Make a new private GitHub repo** and upload everything in this folder, including the hidden `.github` folder.
2. **Add your resume.** Choose one:
   - Put `resume.pdf` (or `resume.txt`) in the repo root. This is fine as long as the repo is private.
   - Or paste the text of your resume into a repo secret named `RESUME_TEXT`
     (Settings → Secrets and variables → Actions → New repository secret).
3. **Edit `config.yaml`**: your target roles, locations, and the most years of experience a job can ask for.
4. **Run it once**: go to the Actions tab → *Daily startup job digest* → **Run workflow**.
   The first run takes about 5–15 minutes because it has to find every YC company's job board. Later runs take a few minutes.

After that it runs every day at about **7:47 AM IST**. You can also click **Run workflow** whenever you want a run.

## Getting the digest

- **GitHub Issue (on by default, no setup):** each day's matches are posted as a new issue in your repo, and GitHub emails it to you. Every digest is also saved in `digests/`, and the latest one is in `latest.md`.
- **Gmail (optional):** add these secrets:
  - `GMAIL_USER`: your Gmail address
  - `GMAIL_APP_PASSWORD`: a Gmail [App Password](https://myaccount.google.com/apppasswords) (this needs 2-step verification turned on)
  - `EMAIL_TO`: where to send it (optional; it uses your Gmail address if you leave this out)
- **Telegram (optional):** create a bot with @BotFather, then add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as secrets.

## Cost

₹0. In a private repo, GitHub gives you 2,000 free Actions minutes a month. This bot uses about 3–5 minutes a day, so roughly 150 minutes a month. Every source it uses is a free public API.

## Tuning tips

- **Too many jobs?** Raise `min_score` to 55–60, or set `sources.yc.regions: ["india", "remote"]`.
- **Missing good jobs?** Lower `min_score` to 30, or add more `target_roles`.
- **A skill isn't being picked up?** Add it to `match.extra_skills`. The bot prints the skills it found in your resume at the start of each run's log.

## Not included

- **Product Hunt:** doesn't have a free public jobs feed.
- **Wellfound and YC's Work at a Startup:** both need you to sign in and block automated access.

Most YC startups also post their jobs on the Ashby, Greenhouse or Lever boards and HN threads listed above, so you'll still see those jobs.
