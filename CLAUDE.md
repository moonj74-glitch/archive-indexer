# Notes for Claude, Claude Code and GPT working on this repo

- Background tool for Jason's Windows PC. It must never open windows, take over the screen,
  mouse, keyboard or browser, or need anyone at the keyboard. Command line only.
- It never moves, renames, edits or deletes Jason's files. Reading and copying only;
  all output goes to its own output, review or state folders.
- API key comes from the BACKGROUND_ANTHROPIC_API_KEY environment variable only;
  without it nothing is sent. Never put a key in this repo.
- Default model claude-opus-5-5 with structured JSON output and server-side refusal
  fallbacks (named in `budget.FALLBACK_FOR`, so every model that may run is priced). Keep the monthly and per-run caps, the dry-run mode and
  usage.jsonl logging working.
- Tests must not call the real API: use tests/fakes.py, and tests/test_sdk_wire.py
  (real SDK against a local stand-in server). Run `python -m pytest` before every push.
- books.toml holds Jason's permanent book codes. Codes never change when titles change.
- Never use Netlify.
