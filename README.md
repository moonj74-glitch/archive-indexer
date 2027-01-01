# Archive Indexer

Archive Indexer reads your old papers and manuscripts and keeps a catalog of them. Claude reads each file and writes down its title, what kind of writing it is, which book it belongs to (by book code), a short summary, and subject tags. The catalog is saved as three files that you, ChatGPT, Claude and Perplexity can all read:

- `CATALOG.md`: grouped by book code, easy to read or paste into a chat
- `catalog.json`: the full data, for programs and AIs
- `catalog.csv`: opens in Excel

It runs in the background on the Claude API, using your monthly API credits. It opens no windows and never touches your mouse, keyboard or browser.

**It only reads your files.** It never moves, renames, edits or deletes anything in the folders it catalogs. Everything it writes goes into the output folder.

## What it does on each run

1. Looks through every folder in `roots` for `.docx`, `.pdf`, `.txt` and `.md` files.
2. Skips any file it already cataloged that hasn't changed (same size and date, or same contents). One case is missed: a file replaced by different contents of exactly the same size, with the old date put back on it.
3. Sends each new or changed file to Claude and saves the catalog after every file, so a stopped run loses nothing and the next run picks up where it left off.
4. Stops when it reaches your per-run or monthly spending cap.

Files that can't be read (a scanned PDF with no text, an old `.doc`) are still listed, with a note saying why. Files that disappear from disk stay in the catalog, marked `missing_since`. If a folder can't be opened, its files are left as they are.

A file with exactly the same contents as another is listed as a `duplicate` of it and isn't paid for. If the original changes later, the copy gets its own description. If a changed file can't be described yet, the catalog keeps the earlier description and says it is for the earlier version. If `catalog.csv` is open in Excel, it is updated on a later save; `catalog.json` always is.

## Set up (once)

You need Python 3.11 or newer. Type these in Command Prompt; `%USERPROFILE%` is your own user folder.

```
cd %USERPROFILE%\api-programs
git clone https://github.com/moonj74-glitch/archive-indexer.git
cd archive-indexer
py -m pip install .
copy config.example.toml config.toml
notepad config.toml
```

In `config.toml`, set `roots` (the folders to catalog) and `output_folder` (where the catalog goes). A Dropbox folder is a good place for the output, so other AIs can be given it.

### Your API key

Put the key in its own environment variable, so it can't get mixed up with Claude Code:

```
setx BACKGROUND_ANTHROPIC_API_KEY "sk-ant-..."
```

Close and reopen the terminal afterwards. The program uses only `BACKGROUND_ANTHROPIC_API_KEY`. If it isn't set, nothing is sent: it never looks for another key. Don't set `ANTHROPIC_API_KEY` for the whole PC: Claude Code also reads that name and would start billing your API credits instead of your Claude plan.

The key is never stored in this repository. `config.toml` is in `.gitignore`.

## Run it

```
py -m archive_indexer --config config.toml --dry-run    # what would be sent and roughly what it costs; no API calls
py -m archive_indexer --config config.toml              # catalog new and changed files
py -m archive_indexer --config config.toml --usage      # this month's spend so far
py -m archive_indexer --config config.toml --retry-failed   # try again on files that were declined or failed 3 times
```

Start with `--dry-run` on a new folder to see the estimated cost.

## Run it in the background on a schedule

`pythonw.exe` runs Python with no window. This creates a task that runs every night at 2 AM:

```
schtasks /Create /TN "Archive Indexer" /SC DAILY /ST 02:00 /TR "\"%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe\" -m archive_indexer --config \"%USERPROFILE%\api-programs\archive-indexer\config.toml\""
```

Change the `pythonw.exe` path to match your Python (`where pythonw` shows it). The PC has to be on at that time. In Task Scheduler you can also tick "Run task as soon as possible after a scheduled start is missed".

Two runs never overlap: a second one exits right away while the first is going, however long that takes.

## Spending caps

In `config.toml`, under `[limits]`:

- `monthly_cap_usd`: all runs in a calendar month together stop here
- `per_run_cap_usd`: one run stops here
- `max_files_per_run`: optional limit on files per run

Before each call it works out the most that call could cost and won't start one that could pass either cap. That is on the high side on purpose: about $0.75 or more for each file with Claude Opus 5.5, though a typical file costs a few cents. `--dry-run` adds up those highest amounts, so expect the real cost to be much lower. After each call the real cost is written to `_state/usage.jsonl` (time, file, tokens, dollars), which is what the monthly total is counted from. A declined first try is counted as well as the answer. If a call breaks off, or the PC stops in the middle of one, the most it could have cost is counted; the real figure is in the Claude Console. A model with no listed price is refused.

Prices used (per million tokens): Claude Opus 5.5 $4 in, $20 out. The model, effort level and the most text sent per file are set under `[claude]`. Very long files (over 400,000 characters by default) are sent as their start, middle and end, and the catalog marks them `partial`.

If a request is declined by Claude's safety checks, the API retries it once on Claude Opus 5 inside the same call. If it is still declined, the file is marked `declined` and not tried again unless you use `--retry-failed`. Network and overload errors, and answers that can't be used, are tried again on the next run, up to 3 times in all. A file whose date changes but whose contents don't (a sync program or a backup touching it) is not sent again for that, and an identical copy of a file that was declined or failed is listed as its `duplicate` instead of being paid for separately. A wrong or missing API key, or an empty credit balance, stops the run at once without marking any file.

## Book codes

`books.toml` lists your permanent book codes and titles. Claude tags a file with a code only when it clearly belongs to that book. Add new books there.

## Files it writes

In `output_folder`: `catalog.json`, `catalog.csv`, `CATALOG.md`.
In `_state` (inside the output folder unless you set `state_folder`): `usage.jsonl`, `archive-indexer.log`, and `run.lock` (it stays there; that is normal). While a paid answer is being filed it is also kept in `answers`. If the catalog can't be saved (open in a sync program, a full disk) or the run stops, the next run files that kept answer instead of paying for the same file again, and then removes it. A kept answer belongs to one file at one path with its exact content.

## Tests

```
py -m pip install pytest
py -m pytest
```

The tests never call the real API: they use a stand-in client, plus a small local server to check the real SDK accepts each request.
