# Newsletter Reader

A desktop app that collects news on any topic from outlet RSS feeds and Google News, lets you pick stories, and has Claude grade them for your readers. Each topic is a **saved configuration** with its own search words, sources, ranking rules and stories. "Filipino American news" is the first one.

## Install on a Mac

The app is built on your Mac from this folder (about 3 minutes, needs Python 3.10+ from python.org):

```bash
bash packaging/build_mac.sh                       # build and install "Newsletter Reader" in Applications
bash packaging/build_mac.sh ~/Downloads/pipeline  # same, and bring in the old reader's stories and API key
```

Then open **Newsletter Reader** from Applications, Launchpad or Spotlight. It runs in its own window; closing the window quits it.

Because it was built on your own Mac, macOS opens it without a warning. A copy sent to **another** Mac is "from an unidentified developer": the first time, double-click it, click **Done**, then go to **System Settings > Privacy & Security**, scroll down and click **Open Anyway**. Removing that step for everyone needs an Apple Developer account ($99 a year) to sign and notarize the app.

## Using it

- **Stories:** Collect new stories, Grade stories with AI, then tick stories to pick them. My picks downloads as CSV.
- **Settings** (top right), for the configuration open in the menu at the top:
  - **Topic words:** Google News searches (one per line, grouped) and filter terms.
  - **Sources:** outlets, their feed addresses and tiers. **Test feeds** checks a feed works before you save.
  - **Ranking:** who the newsletter is for, the weights that make the 0-100 score, tier bonus, sections, flags, what makes a story engaging, and the free-text rubric. Weight changes re-score at once, at no cost. Changes to the grading instructions start a new version, and stories graded before count as ungraded again.
  - **Collecting:** how far back to read, Google News language and country, and the per-run safety limit.
  - **Saved configurations:** create (as a copy, blank, or from the Filipino American setup), rename, delete, import stories from the old reader, and show the data folder.

## Where things are kept

`~/Library/Application Support/Newsletter Reader/`:

```
profiles/<name>/            one folder per saved configuration
    settings.yaml sources.yaml keywords.yaml ranker.yaml rubric.md
    stories.db              its stories, picks, feed state and grades
anthropic_api_key.txt       shared by all configurations
deleted/                    deleted configurations, kept in case you want one back
app.log                     errors, if anything goes wrong
```

The built-in starting points are in `nl/defaults/` (`filipino-american`, `blank`).

## Without the app

- **Windows:** double-click `Start Newsletter Reader.bat`; the reader opens in your browser.
- **Command line:** `python -m nl web` (browser), `python -m nl app` (own window, needs `pip install pywebview`), `python -m nl collect --profile filipino-american`, `python -m nl report`, `python -m nl profiles`.
- **Tests:** `pip install pytest && python -m pytest`

## How far back it reads

Each feed and each Google News search keeps its own "last read" time. A normal run reads back to the last successful read (minus 6 hours of overlap), never further than the configuration's limit; a first run goes back the "first time" number of days. WordPress feeds are paged (`?paged=2`, ...) to reach the cutoff; feeds that don't page and can't reach it get a note in Feed health. Google News returns at most 100 items per search.

## Duplicates and filtering

- A story URL already saved is skipped (tracking parameters, `www.` and AMP versions ignored).
- A headline that nearly matches one from the last 7 days is saved but marked as a duplicate; the original shows "+N similar".
- Sources set to keep only on-topic items keep a story only if it mentions a filter term.
