---
title: Code Sessions
eyebrow: Features
description: Hand a coding task to Claude Code or Codex on your computer. It works in a project folder in the background; you follow it in the chat and approve what it asks.
group: Automation
---

A code session is a coding task your agent hands to **Claude Code** or **Codex** on your own computer. The tool works in a project folder, in the background, in a session of its own. You follow it live in the chat, answer what it asks, and its result comes back to your agent as a message, so the conversation carries on from there.

Your agent decides nothing on its own here: a code session starts only when you ask for one, or when you press the button on an offer it made.

> [!NOTE]
> Claude Code and Codex run under your own sign-in and your own plan. Flowly starts them, passes them the task and shows what they do; it never reads, copies or stores their credentials.

## What you need

- **Claude Code** (the `claude` program) or **Codex** (the `codex` program) installed on the same computer as your agent, and signed in.
- macOS or Linux. Code sessions don't run on Windows yet.
- Your agent running on your own computer. A Flowly cloud computer does not run Claude Code or Codex.

## Turning it on

Code sessions are off until you turn them on, once per agent:

- **During setup**, Flowly Desktop shows a step for it when Claude Code or Codex is on your computer.
- **From the Code tab**, beside **Agents** at the top of the side column: until they are on, it shows the same step. Press **Turn on and give the first task**.
- **Any time later**, open the agent's **Access** page and turn on **Code sessions for _your agent_**. The same card shows whether each tool is ready, not signed in or not installed.

In the config this is `tools.codeSessions.enabled`.

Turning it off doesn't cut a session off mid-step: a session at work finishes its turn, and no new one starts.

## Handing over a task

There are three ways in:

- **Ask your agent.** For example: *"Ask Claude Code to fix the failing login test in ~/projects/app."* The agent writes the task out in full, because the tool sees only the task, not your conversation, memory or other tools.
- **Yourself.** Press **New task** on the **Code** side of the side column, or pick **Give Claude Code a task** or **Give Codex a task** in the chat's **+** menu. Say what should get done and press Enter. Under the words you see what the task is set to: the folder, the tool, when it asks you, and the model. The folder you worked in last and the tool's own model are already chosen; press one to change it.
- **From an offer.** When you want work done in a project folder and a coding tool would do it better, your agent may offer it once. The offer appears above the composer with a **Give it to Claude Code** or **Give it to Codex** button. Nothing starts until you press it.

Every session is under **Code**, beside **Agents** at the top of the side column. What is running, or waiting for you, comes first; the rest is grouped by folder. Sessions you opened yourself in a terminal or in the Claude and Codex apps are there too. Open one to watch each step, answer a permission, send another message to the tool, or press **Stop**. A session you started outside Flowly continues as a copy. You see what was said so far above the message box, with a line where the tool summed the conversation up. To show it, Flowly reads that one session's record on your computer when you open it, and changes nothing in it.

Under a session's message box you see how full the tool's context is, the folder, when it asks you, and the model with its effort. Press the last three to change them; the change holds from your next message.

If Codex is installed twice, as the `codex` command and inside the ChatGPT app, Flowly runs the newer one, so the models match the app's. To always run a particular one, set `tools.codeSessions.codexBin`.

Claude Code doesn't name the windows you closed. To go on with one, press **Can't find a closed Claude Code window?** and pick the folder it worked in.

The number on **Code** says how many sessions are waiting for you. With Flowly in the background, a question comes as a notification. If you don't use it, turn off **Code tab** in Settings, under **Appearance**: you can still start sessions from the **+** menu and open the ones your agent starts from their card in the chat.

Only you start code sessions. People you share your agent with can't start one, write into one or see your sessions, and a turn you didn't write (a goal working while you're away, a scheduled run, a result arriving) never starts or offers one.

## Folders

A code session works in one project folder. To keep the tools out of places they have no business in, Flowly refuses:

- your home folder itself, and the Desktop, Documents and Downloads folders themselves (a project inside them is fine);
- system folders such as `/etc`, `/usr`, `/System` or `/Applications`;
- app data such as `~/Library`, `~/.local` or `~/.cache` (a project in iCloud Drive or another synced folder is fine);
- Claude Code's and Codex's own settings (`~/.claude`, `~/.codex`);
- folders that hold keys or passwords, such as `~/.ssh`, and folders that contain one;
- Flowly's own folders.

One folder takes one session at a time, across all your agents on this computer, so two tools never edit the same files at once. At most three sessions run at once on this computer (`maxConcurrent`).

## Permissions

A code session has its own permission setting, apart from your agent's:

| Setting | What happens |
|---|---|
| **Ask when needed** (default) | The tool's own auto mode decides. It passes safe steps by itself, and only what it stops at comes to you. |
| **Ask every step** | Every command and file change the tool would ask about comes to you first. |

Set the default on the Access page, or choose per session when you start one, and change it later under the session's message box. A question shows where you talk to your agent, in the Flowly app on your phone too, and waits 30 minutes for your answer; no answer counts as no. If your agent's command policy is set to run nothing (`exec.security: deny`), that still wins.

## Models

When you start a session you can pick the model and effort level. The list comes from Claude Code or Codex itself, so it always matches what your plan offers. If you don't pick, the tool uses its own default.

## Seeing your sessions in the tools' own apps

- **Codex**: sessions Flowly starts appear in the Codex app under the folder's project, like any other.
- **Claude Code**: the Claude apps don't list sessions started by another program. Carry them on from Flowly.

## Configuration

Keys live under `tools.codeSessions` in `~/.flowly/config.json` (camelCase on disk):

| Key | Default | What it does |
|---|---|---|
| `enabled` | `false` | Turns code sessions on for this agent. |
| `permission` | `"auto"` | Default permission: `"auto"` or `"ask"`. |
| `turnTimeoutSeconds` | `7200` | Longest a single turn may run. |
| `approvalTimeoutSeconds` | `1800` | How long a question waits for your answer. |
| `maxConcurrent` | `3` | Sessions running at once on this computer. |
| `codexBin` | `"codex"` | Path to the `codex` program when it isn't on `PATH`. |

Claude Code's path is `providers.claudeCode.claudeBin`.

`flowly codex status` shows whether code sessions are on and whether the `codex` program works.

## Earlier versions

Earlier versions ran Codex inside the agent's own turn with the `codex_session` tool, switched with `flowly codex enable` or `/codex`, and could hand tasks to coding CLIs with `delegate_to`. Both are retired; code sessions replace them. `flowly codex enable` and `disable` now only say so. Configs that still hold `tools.codexSession` keep loading and their settings are ignored.

## Related

- [Delegation & subagents](delegation.md)
- [Sandbox & approvals](../using-flowly/sandbox-and-approvals.md)
- [Providers & models](../using-flowly/providers-and-models.md): running your agent itself on a ChatGPT subscription, a different feature that also uses the Codex sign-in
