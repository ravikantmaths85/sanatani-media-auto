# sanatani-media-auto

Zero-cost, YouTube-only automated pipeline for a Sanatani & Hindu mythology channel.
One run picks the next unused topic, writes the script with Gemini, narrates it with
`edge-tts`, gathers openly licensed visuals, renders the MP4 with FFmpeg, uploads to
YouTube and records the upload.

```mermaid
flowchart LR
    A[config.json<br/>20 topics] --> B[Gemini 4 Hydrogen<br/>script + title + tags]
    B --> C[edge-tts<br/>Hindi voice + word timings]
    C --> D[Wikimedia Commons<br/>then Pixabay]
    D --> E[FFmpeg<br/>Ken Burns + captions]
    E --> F[YouTube Data API v3]
    F --> G[posted_history.json<br/>committed back]
```

## Files

| File | Purpose |
|---|---|
| `config.json` | Channel settings, voice, model IDs, privacy default, 20 topics |
| `generate_and_publish.py` | The whole pipeline in one script |
| `posted_history.json` | Which topics are done, with video IDs |
| `.github/workflows/pipeline.yml` | Manual runs + off-peak schedules, commits history back |
| `scripts/get_refresh_token.py` | One-time helper that produces `YT_REFRESH_TOKEN` without printing it |

## The five secrets to add

Repository → Settings → Secrets and variables → Actions → New repository secret.

| Secret | Where it comes from | Notes |
|---|---|---|
| `GEMINI_API_KEY` | aistudio.google.com → API keys | Free tier, no card. Used with `gemini-4-hydrogen`, falling back to `gemini-3.5-flash-lite` |
| `PIXABAY_API_KEY` | pixabay.com/api/docs | Free account, key shown at the top of the docs page |
| `CONTACT_EMAIL` | your own email | Only used in the Wikimedia Commons User-Agent header (keeps the 200 req/min allowance) |
| `YT_CLIENT_ID` | Google Cloud Console → OAuth client (Desktop app) | Enable YouTube Data API v3, publish the consent screen to In production |
| `YT_CLIENT_SECRET` | same OAuth client | |
| `YT_REFRESH_TOKEN` | `python3 scripts/get_refresh_token.py` | Written to a file, then `gh secret set YT_REFRESH_TOKEN < file` |

## First test run

1. Actions → **YouTube Pipeline** → **Run workflow**.
2. `mode = short`, `test_mode = true`.
3. Wait for the green tick, then download the `preview-short` artifact (kept 2 days).
4. The upload in test mode is always **private**, whatever `youtube_privacy` says.

## Going live

1. Set `youtube_privacy` to `unlisted` in `config.json` (review, then flip to `public`).
2. Uncomment the two `schedule:` cron lines in the workflow.
3. Leave the Codespace stopped; Actions does not need it.

## Free-tier reality check

- Private repo: 2,000 Actions minutes/month. A short run is roughly 4–6 minutes, a long-form run 12–18 minutes, so a daily short plus two long-form videos a month sits near 300 minutes.
- Artifacts are only uploaded on test runs, with 2-day retention, so the 500 MB storage stays clear.
- YouTube API: `videos.insert` has its own daily allowance; `thumbnails.set` costs 50 units from the 10,000/day pool. A `403 quotaExceeded` stops the run cleanly instead of retrying.
- Codespaces is optional. The pipeline runs on Actions alone, so the 60 free core-hours are only needed if you want a cloud editor.

## Editorial guardrails built into the prompt

- No invented shlokas, verse numbers or quotations; teachings are paraphrased and attributed to the text.
- Respectful tone, no sectarian put-downs, no "secret knowledge" framing.
- Visual credits and sources go into the video description automatically.
- YouTube's inauthentic-content policy: rotate angles, keep the sources line, and edit a script now and then.

## Model IDs (verified Dec 2026)

`gemini-4-hydrogen` and `gemini-3.5-flash-lite` both exist on the free tier. They live in
`config.json`, so a future rename is a one-line change.
