# clipper

Finds highlight moments in live streams and old videos, cuts them to 9:16 clips (optionally with burned-in captions), and posts them to the accounts you choose, on a schedule, through official platform APIs.

## Quick start (web app)
    python -m pip install -r requirements.txt     # FFmpeg must be installed too
    python -m clipper web                         # opens the app in your browser
Everything below can be done from the browser: **Dashboard** (stats, running jobs with live logs, missing tools), **New job** (clip a video link, file or live stream), **Review** (watch, edit title, approve/reject), **Accounts** (add, connect and sign in to YouTube/TikTok/Instagram/X), **Posting** (start/stop the posting worker, today's plan, recent posts) and **Settings**. Keep the terminal window open while you use it; Ctrl+C stops the app and any running jobs.
- Runs only on your computer (127.0.0.1). Every request needs the random token in the printed link, and credentials you enter are saved in private files next to the app (`accounts/`, `*_app.json`, `client_secret.json`).
- Jobs run as separate processes using the same CLI described below, so you can still use the terminal if you prefer.
- A posting-worker **dry run** only prints what would be posted; it never changes the database.
- Settings are saved to `settings.json` and apply to jobs you start afterwards.

## When the network is bad
- **Downloads** that fail because of the network are retried automatically: the app waits for the internet to come back (up to 30 minutes per retry), then resumes from the partial file instead of starting over. Up to 8 attempts. Permanent problems (private or removed video, bot check) stop at once with the real reason. Both limits are in Settings > Network.
- **Retry button:** any failed or stopped job on the Dashboard has a **Retry** button that runs it again (a download resumes).
- **Live streams** reconnect if the connection drops, for up to 5 minutes (Settings > Network). After that the job ends normally and the clips made so far are kept.
- **Uploads** that fail because of the network are retried every 5 minutes. They never count as a failed clip and never pause the account; a bad login or quota error still does.
- The job log shows download progress in 10% steps.

## Command line (optional)
    python -m clipper.cli setup         # choose accounts/platforms (interactive)

## Use
    # clip a live stream while it runs; chat spikes count as a highlight signal
    python -m clipper.cli live https://twitch.tv/CHANNEL --twitch-chat CHANNEL --captions
    python -m clipper.cli live <stream url> --youtube-chat <watch URL or 11-char id> --captions --name streamA
    # clip an old stream / video (URL or local file)
    python -m clipper.cli vod  https://youtube.com/watch?v=ID --captions
    python -m clipper.cli vod  https://youtube.com/watch?v=ID --ranges "12:04-12:48, 1:05:10-1:05:55"
    # accounts
    python -m clipper.cli accounts list | add | remove | enable | disable | auth ID
    # post on each account's own schedule
    python -m clipper.cli post --dry-run --once      # safe preview
    python -m clipper.cli post                       # real posting, keeps running
    python -m clipper.cli status

## Hook trimming and review queue
    python -m clipper.cli vod <url or file> --captions --hook-trim     # clips wait for your approval
    python -m clipper.cli review                                       # opens the review screen in your browser
    python -m clipper.cli queue | approve ID... | reject ID...         # same thing from the terminal
    python -m clipper.cli post                                         # posts APPROVED clips only
- `--hook-trim` (needs the same Whisper model as captions): each clip opens on its strongest sentence (questions, exclamations, punchy words, numbers score up; openers like "and"/"but"/"so" score down; long setup before the loudest moment is penalised), ends on a finished sentence, and drops dead air at the end. It never trims below `min_clip_len` (15s) and keeps the loudest moment. The opening sentence is saved as the clip's default title.
- Review screen (127.0.0.1 only, every request needs the token in the printed URL): watch the clip, edit the title, **A**pprove / **R**eject / **S**kip, arrow keys to move. Only approved clips are ever posted. An edited title wins over the account template, which wins over the hook text.
- `--auto-approve` skips the queue. Clips from older database versions count as approved.
- `max_clip_len` now defaults to 60s.

## Accounts and platforms
- Stored in `accounts.json` (no secrets). Each account has its own `posts_per_day`, optional `post_windows`, optional `source` (only post clips from one stream name), title template and description.
- YouTube: create an OAuth client in Google Cloud Console, save it as `client_secret.json`, then `accounts auth ID` signs in one channel and saves its token in `./accounts/`.
- One clip goes to at most ONE account per platform (two YouTube channels never get the same video), but can be cross-posted to different platforms.
- TikTok (`mode` draft | direct): needs an app at developers.tiktok.com (Login Kit + Content Posting API).
  - **draft** (default, scope `video.upload`): the clip lands in your TikTok inbox and you tap Post in the app. Max 5 pending drafts per 24h.
  - **direct** (scope `video.publish`): posts automatically, but TikTok forces unaudited apps to private (the uploader defaults to `SELF_ONLY`). TikTok's guidelines list "a utility tool to upload to accounts you or your team manage" as not acceptable for the audit, so plan on draft mode unless your use case genuinely qualifies.
  - `accounts auth ID` prints the authorize URL; you paste back the redirect URL. Access tokens refresh automatically.
- X (Twitter): API v2 chunked video upload, then a post. Needs an app at developer.x.com with OAuth 2.0 user auth (read+write) and a registered redirect URI. `accounts auth ID` does the PKCE login (you paste back the redirect URL); tokens refresh automatically (they rotate, so don't copy token files between machines).
  - **Cost:** the X API is pay-per-use now (no free tier for new developers). A post is billed per request, and a post containing a URL costs about 13x more, so URLs are stripped from captions unless you set `--option allow_links=true`. Captions are trimmed to 280 characters (`--option max_chars=...` for Premium accounts). When credits run out the account pauses for the day.
  - X rejects duplicate post text, so keep titles unique (the default `Highlight #{id}` is).
- Instagram Reels (Graph API): needs an Instagram Business/Creator account and a Meta app with content publishing. `accounts auth ID` takes the Instagram user id + a long-lived access token (refresh before 60 days). Publishes automatically; checks Meta's 100-posts/24h limit before uploading.
  Options: `--option graph_version=v25.0 --option graph_host=graph.facebook.com --option share_to_feed=true`.
- 3 failed uploads in a row pause that account for the day (usually an expired login). A quota error pauses it too.

## Captions
Local Whisper (faster-whisper, free). The default model is `small`. `medium` and `large-v3` are more accurate and slower; Settings > Caption device `cuda` uses an NVIDIA GPU. Decoding searches several candidates and drops repeated or very unsure words. Words are burned in as 3-word chunks with the current word highlighted, in the lower third clear of platform UI. If transcription fails, the clip is still produced without captions. First run downloads the model. `--caption-language en` skips auto-detection and is more accurate when you know the language.

## Exact times
Leave times blank and a video or live stream is clipped automatically from loudness (and chat, when live). On a video, **Exact times** (or `--ranges`) cuts only those windows, at those times, and turns auto-detection off for that job. Example: `1:12:04-1:12:48, 5:10-5:40`. Live streams stay automatic.

**Find moments** scans a video and lists recommended start–end times with a score. Nothing is cut. Edit or delete those lines on the job card, then **Cut these times**, or **Schedule these** for later. The same scan from the terminal is `vod <url> --suggest`.

## Schedule a job
On New job, set **When** and click **Schedule**. At that local time the app starts the job: a video (with or without exact times) or a live stream. Tomorrow at 09:00 is filled in.

The app has to be open at that time. Closing the window does not delete the schedule. The next time you open the app, any job whose time has already passed starts then. Cancel a waiting job from New job or the Dashboard.

## Highlight signals
Loudness vs rolling baseline, plus chat velocity when live (Twitch IRC, or YouTube live chat via pytchat: no key, no quota, but it reads the public chat page so it can break if YouTube changes it).

## Tests
    python tests/test_all.py && python tests/test_platforms.py && python tests/test_review.py && python tests/test_web.py && python tests/test_resilience.py
    # optional: drives every screen of the web app in a simulated browser
    cd tests && npm install jsdom && cd .. && python tests/run_ui_test.py
Platform tests use a fake HTTP session that follows the documented TikTok and Instagram request flows. Covers captions rendering, chat-only highlights, accounts, per-platform exclusivity, schedule plans and failure handling.
Never run against the real TikTok/Instagram/YouTube servers (no network or credentials in the build sandbox), so expect to adjust small details on first real use. Also not tested: Whisper model download/transcription itself (stubbed), real Twitch/YouTube chat connections, real streamlink/yt-dlp downloads and YouTube uploads (no network/credentials there).
# clipperWeb
