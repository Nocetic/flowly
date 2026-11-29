---
title: Browser Control
eyebrow: Features
description: Your agent works in web pages in Flowly's own browser, inside Flowly Desktop, where you watch every action — with a plan-and-evidence layer to keep multi-step tasks honest.
---

Two tools power this: `browser_tab` for the actions, and `browser_plan` for keeping multi-step browser tasks honest.

> [!NOTE]
> Both tools are off by default. They register only when `tools.browserTab.enabled` is `true` in `~/.flowly/config.json`; `browser_plan` registers alongside `browser_tab`.

## `browser_tab`

Drives Flowly's browser: the one inside Flowly Desktop, or on a cloud computer the browser on its screen. A single `action` parameter selects what to do, with per-action arguments. The available actions:

| Action | Purpose |
|---|---|
| `read_page` | Read the current page |
| `get_page_text` | Extract page text |
| `navigate` | Go to a URL |
| `click` | Click an element |
| `type` | Type text |
| `form_input` | Fill a form field |
| `upload_file` | Upload a file |
| `upload_image` | Upload an image |
| `hover` | Hover over an element |
| `find` | Find an element |
| `wait` | Wait |
| `evaluate` | Evaluate JavaScript |
| `console_log` | Read console logs |
| `dialog` | Handle a dialog |
| `screenshot` | Capture the page |
| `scroll` | Scroll |
| `key` | Send a keystroke |
| `tabs_list` | List open tabs |
| `tabs_create` | Open a new tab |
| `tabs_close` | Close a tab |
| `tabs_context` | List open tabs (same as `tabs_list`) |
| `read_network_requests` | Read network requests |
| `batch` | Run a batch of actions |

It is a real, visible browser, not a headless session: you sign in to a site once in Flowly's browser and both you and the agent stay signed in there. Sensitive sites (banking, government sign-in, healthcare, password managers) and local network addresses are closed to the agent; you do those steps yourself in the same browser.

Several chats can use the browser at the same time, and each works in its own tabs. A chat opens its own tab the first time it goes to a page, and every later action that names no tab stays there, so one chat never reads or types in another chat's page by accident. The tab list tells the agent whose each tab is: this chat's, another chat's, or yours. Your own tabs are shared: a chat can read the page you have in front when you ask about it. The browser does one action at a time, so a chat that finds it busy waits its turn and tries again. Which chat owns a tab survives quitting and reopening Flowly Desktop: each chat finds its own tabs again.

## `browser_plan`

An explicit plan-and-evidence layer for browser tasks. Long browser flows tend to drift after many tool calls — the agent forgets what it was doing or reports success when the page state does not match the request. `browser_plan` solves this by making the agent commit to a plan up front and verify each step with evidence before marking it done.

It has four actions:

| Action | Purpose |
|---|---|
| `create` | Start a plan (`goal`, `steps`) |
| `view` | View the current plan |
| `update_step` | Update a step's status (must attach evidence before `done`) |
| `complete` | Complete the plan |

Each step carries a `successCriteria` and an `evidence` slot — a screenshot description, DOM observation, or URL change — that must be filled before the step can move to `done`.

## How the connection works

Flowly Desktop's browser connects to the agent running on the same computer by itself whenever Flowly Desktop is open; **Settings › Browser** has the switch that lets the agent use it. A cloud computer's agent uses the browser on that computer's screen instead. You enable the tool and see whether the browser is connected through the `/browser` modal (below).

> [!IMPORTANT]
> With Flowly Desktop closed (and no cloud screen), `browser_tab` actions cannot reach a browser. Flowly has no browser extension: a shell command such as `open https://…` opens your own default browser, outside Flowly, where the agent cannot see the page.

## The `/browser` slash command

In the TUI, `/browser` opens the Browser Use modal, where you can:

- Toggle the `browser_tab` enable flag on or off.
- See whether Flowly's browser is connected right now.

Saving the toggle restarts the gateway so the change takes effect; the TUI confirms with `browser_tab enabled` / `disabled · gateway restarted`.

## Configuration

| Key | Purpose |
|---|---|
| `tools.browserTab.enabled` | Enables `browser_tab` (and `browser_plan`). Default off. |

> [!TIP]
> You can flip this key by hand in `~/.flowly/config.json`, but using `/browser` is preferred since it also restarts the gateway for you.

## Related

- [Computer use](computer-use.md)
- [MCP](mcp.md)
- [Tools reference](../reference/tools.md)
- [Slash commands](../reference/slash-commands.md)
