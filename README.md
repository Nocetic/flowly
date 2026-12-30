<div align="center">

# Flowly

**The personal AI agent you own.**<br>
Tell it a job once. It does it every day, on your computer, and asks before an email goes out.

<img src="assets/workflow.webp" alt="You ask for a morning email routine in one sentence. Flowly builds the workflow, runs it at 8:00, drafts a reply and waits for your OK before sending it." width="100%">

[**Download for Mac, Windows, iPhone and Android**](https://useflowlyapp.com/en/download) &nbsp;·&nbsp; [Docs](https://useflowlyapp.com/docs) &nbsp;·&nbsp; [What's new](https://useflowlyapp.com/changelog)

</div>

Or install just the agent, with your own model keys and no account:

```bash
curl -fsSL https://useflowlyapp.com/install.sh | bash
```

<sub>macOS and Linux. On Windows, in PowerShell: <code>irm https://useflowlyapp.com/install.ps1 | iex</code></sub>

If Flowly is useful to you, [give it a star](https://github.com/Nocetic/flowly). It is how other people find it.

---

## What you can do with it

### Hand over a job that repeats

Say it in the chat and your agent draws the steps. Try it first without sending anything, then turn it on. A workflow can start on a schedule, from a message, a new email, a GitHub event or a webhook. Every run leaves a record: what each step was given, what it returned and how long it took. [Workflows](content/docs/features/workflows.md)

<table>
<tr>
<td width="50%" valign="top">

### Put Claude Code and Codex to work

<img src="assets/code.jpg" alt="Flowly handing a bug to Claude Code and asking before a command runs" width="100%">

Your agent writes the task, Claude Code or Codex does it in your project folder, under your own sign-in and plan. You follow along in the chat and approve what it asks for. macOS and Linux. [Code sessions](content/docs/features/code-sessions.md)

</td>
<td width="50%" valign="top">

### Keep more than one agent

<img src="assets/group.jpg" alt="Four agents in a group chat working out a pricing page" width="100%">

Give each one its own memory, model and connections, then put them in a group. They answer you, call each other in, and in free talk go on among themselves up to the limit you set. [Agents](content/docs/features/bots.md) and [groups](content/docs/features/bot-groups.md)

</td>
</tr>
</table>

### And the rest

<table>
<tr><td width="22%"><b>Memory</b></td><td>It remembers people, decisions and preferences across every chat. You can read what it knows, correct it and undo a change. <a href="content/docs/features/memory.md">Memory</a></td></tr>
<tr><td width="22%"><b>Your channels</b></td><td>Telegram, WhatsApp, iMessage, Discord, Slack, Teams, email and phone calls, all talking to the same agent.</td></tr>
<tr><td width="22%"><b>Your computer</b></td><td>Files, a shell that asks first for anything beyond reading, documents, the web, and <a href="content/docs/features/computer-use.md">control of Mac apps</a>.</td></tr>
<tr><td width="22%"><b>MCP, both ways</b></td><td>Connect any MCP server, or use Flowly as one from Claude Desktop, Cursor or Claude Code. <a href="content/docs/features/mcp.md">MCP</a></td></tr>
<tr><td width="22%"><b>Skills</b></td><td>146 included. Add your own in Markdown, in the open <a href="https://agentskills.io">agentskills.io</a> format. <a href="content/docs/features/skills.md">Skills</a></td></tr>
<tr><td width="22%"><b>Plugins</b></td><td>New tools, commands, channels and hooks in Python. <a href="content/docs/features/plugins.md">Plugins</a></td></tr>
</table>

---

## Set up your own

```bash
flowly setup                     # pick a model provider, connect your channels
flowly service install --start   # keep it running, also after a restart
```

Now write to it from the channel you connected, or ask one thing straight away:

```bash
flowly agent -m "What needs an answer in my inbox today?"
```

**Models.** Bring a key for OpenRouter, Anthropic, OpenAI, Gemini, Groq, xAI or Zhipu, or run a local one and pay nobody:

```bash
flowly setup ollama --model gemma4
flowly setup local --api-base http://localhost:1234/v1 --model <id>   # LM Studio, vLLM, llama.cpp
```

It runs on a laptop, a Mac mini or a small VPS. The [self-hosting guide](content/docs/using-flowly/self-hosting.md) covers all three.

<details>
<summary><b>More commands</b></summary>

```bash
flowly doctor                  # check config and health
flowly restart                 # restart the background service
flowly update                  # get the latest version
flowly memory list             # read and correct what it remembers
flowly mcp install <name>      # add an MCP server from the catalog
flowly mcp serve               # offer Flowly as an MCP server
flowly login                   # optional: connect a Flowly account
```

`flowly --help` lists everything.

</details>

---

## What is in this repository

The agent itself, under Apache 2.0: its memory, tools, skills, channels, workflow engine and the gateway every client connects to. It is the same agent that runs inside Flowly's apps, not a cut-down build, and it works without a Flowly account.

The Mac, Windows, iPhone and Android apps are separate and not open source. The pictures on this page show the Mac app with sample data. Workflows, groups and code sessions run in this agent, and you draw and follow them in the apps. The full list is in [Open source vs. Desktop & Cloud](content/docs/using-flowly/desktop-vs-oss.md).

On macOS and Linux the gateway runs inside the system sandbox (`sandbox-exec`, `bwrap`). Turning on code sessions, or running an agent on Claude Code, starts it without that sandbox, because those tools need their own sign-in and files. Windows has no sandbox yet. The trust model, and how to report a problem, are in [SECURITY.md](SECURITY.md).

---

## Develop from source

Clone it anywhere and run it. Flowly keeps its state in one place — `~/.flowly`
— and a checkout uses that same state, so there is no second config to keep in
sync and nothing to set up twice:

```bash
git clone https://github.com/Nocetic/flowly.git
cd flowly

uv run flowly setup       # first time on this machine: pick a provider
uv run flowly gateway     # your code, serving the usual gateway port
```

**Already use Flowly?** Skip the first line — your provider, memory and
channels are already there, and the gateway will use them. **New to it?** The
agent can't answer without a provider, so `setup` is the one step that isn't
optional; it takes a minute and you never repeat it.

**Using the Flowly apps?** Sign in to your Flowly account instead of `setup`,
and register this machine once:

```bash
uv run flowly login --no-relay   # sign in; --no-relay skips the old relay entry
uv run flowly server connect     # this machine shows up in Desktop, iOS and Android
uv run flowly gateway
```

That's it. Edit, restart, repeat.

If Flowly is already installed and running, its service holds that port — and
the gateway handles the handover itself: it asks, stops the service, serves in
its place, and restores the service when you press Ctrl+C. Nothing else to
learn.

Tests and lint:

```bash
uv pip install -e ".[dev]"    # pytest + ruff
uv run pytest                 # 11,000+ tests
uv run ruff check flowly/
```

**Working on Flowly Desktop or the iOS app?** Nothing extra — they connect to
the gateway on its usual port, which is now yours.

**Want an instance that can't touch your real one?** For risky work — a
migration, a destructive experiment, a second agent running side by side —
`scripts/dev-install.sh` builds a fully isolated instance (its own home, port,
and account). It's the exception, not the starting point.

Full walkthrough — system dependencies, the isolated instance, PR conventions —
in **[CONTRIBUTING.md](CONTRIBUTING.md#development-setup)**.

---

## Community

- [Issues](https://github.com/Nocetic/flowly/issues) for bugs and ideas. Pull requests are welcome, start with [CONTRIBUTING.md](CONTRIBUTING.md).
- [Docs](https://useflowlyapp.com/docs), with their sources in [`content/docs/`](content/docs).

## License

[Apache 2.0](LICENSE). Fork it, ship it, embed it. Self-hosted use with your own LLM keys is unrestricted. Commercial use of *Flowly Cloud* credentials (account / relay / gateway tokens) is governed by our [Acceptable Use Policy](https://useflowlyapp.com/terms#acceptable-use) — broadly: use them via official Flowly clients, not custom harnesses that proxy our subscription.

---

## Acknowledgments

Inspired by [Claude Code](https://github.com/anthropics/claude-code) (Anthropic) and the broader open-source agent community. Built by [Nocetic Limited](https://useflowlyapp.com).
