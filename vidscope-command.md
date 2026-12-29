---
description: Teardown of a reel or YouTube video with vidscope (modes: style, info, full, both)
argument-hint: <url-or-file> [--mode style|info|full|both] [--focus "angle"]
allowed-tools: Bash(vidscope:*), Read
---

Run `vidscope $ARGUMENTS` with Bash (10 minute timeout). Don't run anything else first.

When it finishes, read the report file it printed (report-<mode>.md) and reply with:
- the TL;DR
- for style mode: the hook teardown and the replicate-it template
- for info or full mode: the step-by-step and the tools table

For follow-up questions, answer from that report, the folder's transcript.txt and context_<mode>.md.
Only open frame images if the question is about something visual.
