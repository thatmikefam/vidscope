# vidscope

Paste a TikTok, Instagram Reel, Facebook Reel, YouTube Short or YouTube video and get a report on how it was made and what it teaches: the hook, the beat map, every cut and transition, the delivery, a shot list, a script skeleton you can reuse, and a chunk-by-chunk breakdown of the information in it.

I built it to study short-form video for my own content. Everything that can be measured runs as code on your Mac for free (download, cut detection, loudness, a local Whisper transcript, words per minute, filler words), and Claude only sees the frames and context that need judgment. It runs on your Claude subscription through `claude -p`, not an API key, and logs the estimated cost of every call.

Built with Claude Code by [Michael Famiglietti](https://mikedoesmarketing.com). macOS only.

## Desktop app

`./install.sh` also builds `~/Applications/vidscope.app` (macOS's own tools, no Electron). Drag it to the Dock.

- Paste a link (or drop a video file on the top bar), pick Full, Style, Info or Both, press Analyze. Progress shows on the left and on the job screen.
- The library lists everything in `~/vidscope`. Open one: the report rendered (every timestamp jumps the video), the transcript, the frames, Copy report, Copy for Claude.
- Ask about this video: a Claude chat beside every report. It reads the report and transcript, and frames only when the question is visual. Attach files by dropping them on the box.
- Create: a chat across several videos, for making your own content from what they do well.
- My context: your voice, audience and rules (`~/vidscope/_context.md`). Every chat reads it before writing anything for you.
- Chats run on your Claude subscription (`claude -p`, never an API key), Sonnet by default, $1 cap per message. Each message shows its estimated cost and is logged in `~/vidscope/usage.csv`.
- The server listens on 127.0.0.1 only, with a random key per launch that only the app's window gets.

Command line: Give it a TikTok, Instagram Reel, Facebook Reel, YouTube Short, YouTube video or local file. Get a report folder.

## Install (once, re-run to upgrade)

```bash
git clone https://github.com/thatmikefam/vidscope.git
cd vidscope && chmod +x install.sh && ./install.sh
```

## Pick a mode

| Mode | Use it when | What you get | Web research |
|---|---|---|---|
| `style` | You want to copy how it's made and said | Hook teardown, beat map, delivery and phrase bank with reusable [blank] patterns, shot list, every transition, edit recipe, replicate-it template and script skeleton | No (cheapest) |
| `info` | You want everything it teaches | Chunk-by-chunk extraction with no gaps, on-screen-only info, step-by-step, tools with verified links, claims check, frameworks, gaps, coverage check, automatic follow-up for anything the code audit says is missing | Yes |
| `full` (default) | Both, one report | Everything above | Yes |
| `both` | Both, two separate reports | report-style.md + report-info.md | info only |

```bash
vidscope "<url>" --mode style
vidscope "<url>" --mode info
vidscope "<url>" --focus "how their DM funnel works"
vidscope ~/Movies/draft.mp4 --mode style --open
vidscope url1 url2 url3 --mode info
vidscope --reanalyze ~/vidscope/<folder> --mode style
vidscope --usage
vidscope --update
```

## How it keeps usage down

- Everything measurable is done by code on your Mac, for free: download, cut and transition detection, loudness, transcript (local Whisper), WPM, filler words, phrase repetition, engagement math, and the coverage audit.
- Claude only gets what needs eyes and judgment: the frames and the context file.
- Lean Claude call: only the tools the mode needs (style = Read only), none of your MCP servers or skills loaded, a short custom system prompt, a turn cap, and a $ cap per call (`--max-budget`, default 2.00).
- Fewer, better frames: the budget scales with video length, and near-identical frames (static slides, a talking head that didn't change) are dropped before Claude sees them.
- Sonnet by default. `--model opus` when you want it deeper.
- Cache: the same link is never downloaded twice, and an existing report for that mode returns instantly with zero usage. `--fresh` forces a redo.
- Every Claude call is logged to `~/vidscope/usage.csv`. `vidscope --usage` shows calls and estimated spend for the last 30 days and the year.
- `--no-ai` = zero Claude usage, everything else still runs.

## Output folder: ~/vidscope/<date>_<platform>_<creator>_<title>/

| File | What |
|---|---|
| report-<mode>.md | The report, plus a code-generated appendix: coverage audit, caption, full transcript, top comments |
| transcript.txt / .srt / .json | Timestamped transcript (word timing in json) |
| frames_<mode>/ | The frames Claude read |
| contact_sheet.jpg | Whole video at a glance |
| data.json | Every computed number |
| context_<mode>.md | Exactly what Claude read |
| metadata.json, video.mp4, thumbnail.jpg | Raw source |

## Notes

- Instagram and Facebook usually need login cookies. On failure it retries with Chrome. Use `--browser safari` (or firefox, brave, arc) if you're logged in elsewhere.
- Cut sensitivity: `--threshold 0.2` for subtle cuts, `0.4` for shaky handheld footage.

## License

MIT. Download only videos you have the right to study, and follow each platform's terms.
