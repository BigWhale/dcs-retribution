# Retribution: notes for AI agents

This is our own Retribution, a fork of dcs-retribution. It runs the dynamic campaign together with DCS Companion, whose repository is the parent folder. Read that repository's `AGENTS.md` first: its working agreements and testing rules hold here too. How the dynamic campaign works: `campaign/retribution/README.md` there; what is open: `CAMP.md` there.

- Work is on `main`. `upstream` is the original project: we merge its `dev` into `main`. Nothing goes to upstream, no pull requests.
- Commit and push only when asked.
- **Saves:** never support saves from before a change. No migrations, no default for old saves.
- **Never start Retribution (`qt_ui/main.py`) on the Mac.** It runs on lake; deploy with `campaign/retribution/deploy-lake.sh` of the parent repository.
- **Checks:** `venv/bin/black` on the files touched; `venv/bin/mypy game qt_ui tests` with no new errors (1185 on 2026-12-23); `PYTHONPATH=. QT_QPA_PLATFORM=offscreen venv/bin/pytest` for the tests. Few tests, through real entry points.
- Stock DCS only: no work for mods.
- New loggers must be named in `resources/default_logging.yaml`, or their lines vanish.

## Upstream's own notes for agents

They are in `upstream/`, moved out of the way because they ask for upstream's pull request process and for old saves to keep working. Do not follow them as rules. When a merge changes or brings back such files, put them there again. Useful in them:

- `upstream/REVIEW.md`, sections 2 and 3: what breaks often in this code (sides and kinds of bases, code that exists twice, units of measure) and how DCS's AI takes tasks, options and loadouts.
- `upstream/skills/update-pydcs/`: how to bring pydcs to a new DCS version from an export. Read `.claude/skills/` in it as `upstream/skills/`, `venv/Scripts/python.exe` as `venv/bin/python`, and leave out its pull requests.
- `upstream/skills/mod-support/`: only for mods, so not for us.
