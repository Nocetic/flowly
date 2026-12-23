---
title: Features
eyebrow: Features
description: Everything Flowly can do beyond chat — memory, automation, delegation, voice, browser control, and extensibility.
---

Flowly is a full agent, not just a chat box. These features work together across every channel — one shared memory, one set of skills, one set of tools.

## Knowledge & memory

- **[Skills](skills.md)** — drop-in Markdown recipes the agent loads on demand, including skills created from `/learn`.
- **[Skill bundles](skill-bundles.md)** — group skills under a single `/slug`.
- **[Memory](memory.md)** — durable, self-maintaining notes plus a searchable index; it learns across sessions ("dreaming") and queues uncertain facts for your review.
- **[Knowledge graph](knowledge-graph.md)** — a temporal store of entities and facts.

## More than one agent

- **[Bots](bots.md)** — separate agents on one machine, each with its own keys, memory, skills and permissions. Nothing one learns reaches another.
- **[Bot groups](bot-groups.md)** — two to six bots in one conversation, with per-member control over who answers and who waits to be called.

## Automation

- **[Standing goals](goals.md)** — an objective the agent keeps working toward across turns, judged after every turn.
- **[Workflows](workflows.md)** — a saved set of steps your agent runs for you: agents, checks, questions to you, sends and code sessions, tried first without sending anything.
- **[Board](board.md)** — a cross-channel task board the agent runs, sequentially or in parallel.
- **[Cron](cron.md)** — schedule any prompt to run on a timer.
- **[Heartbeat](heartbeat.md)** — a recurring self-check that lets the agent act on its own between messages.
- **[Delegation](delegation.md)** — spawn subagents and multi-agent teams for parallel work.
- **[Code sessions](code-sessions.md)** — hand a coding task to Claude Code or Codex on your computer and follow it in the chat.

## Control

- **[Plan mode](plan-mode.md)** — a standing mode where the agent proposes a plan and waits for your approval before it changes anything. `Shift+Tab` to it, or `/plan`.

## Oversight

- **[Activity](activity.md)** — the work your agent did, one task per piece of work, titled and summarized by its own model; open any step to see exactly what the tool was given and returned. Conversation never lands here.
- **[Audit log](audit-log.md)** — the forensic record of every model and tool call, as daily JSON lines on your machine.

## Interfaces

- **[Voice](voice.md)** — phone calls over Twilio with speech-to-text and text-to-speech.
- **[Browser](browser.md)** — your agent works in web pages in Flowly's browser, where you watch it.
- **[Computer use](computer-use.md)** — control the macOS desktop via Accessibility.
- **[Meeting coach](coaching.md)** — live, in-meeting assistance.

## Media

- **[Image generation](image-generation.md)** — text-to-image (FLUX, Stable Diffusion, Recraft, Ideogram); the picture rides the assistant's reply on every channel.
- **[Artifacts](artifacts.md)** — render HTML, SVG, Markdown, charts, and forms the agent creates.
- **[Flowlets](flowlets.md)** — live, interactive mini-screens the agent builds for you: trackers, checklists, dashboards, forms. Native on every device, driven by your own data, entirely local.

## Extend

- **[Plugins](plugins.md)** — add custom tools, hooks, slash commands, and channels.
- **[MCP](mcp.md)** — connect external Model Context Protocol servers, or run Flowly as one.

## Related

- [Tools reference](../reference/tools.md)
- [Channels](../channels/overview.md)
- [Integrations](../integrations/linear.md)
