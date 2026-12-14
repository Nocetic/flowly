---
title: Workflows
eyebrow: Features
description: A saved set of steps your agent runs for you, the same way every time. Make one from the chat, try it without sending anything, and turn it on when it does what you want.
group: Automation
---

A **workflow** is a saved set of steps your agent runs for you. You describe a job once; Flowly keeps it as a flow and runs it the same way every time: when you start it, or on a schedule. Your agents do the thinking, Claude Code or Codex can do the coding, and the flow stops to ask you wherever you want a say.

Every run leaves a record you can open: what each step was given, what it returned, how long it took and why it failed.

> [!NOTE]
> This first version has no canvas yet. You see a flow as a list of steps, and you change it by talking to your agent. A visual editor comes later.

## Turning workflows on

Workflows start off. Open **Automations**, find the **Workflows** section and press **Turn on**. Until then your agent cannot make or run a flow.

Turning workflows off again stops anything new: no flow is made, changed, run or deleted. Runs already going finish, and you can still read them, answer what waits for you and stop them.

Each flow also starts off. A new flow is a **draft**: it is saved, you can read it and try it, but it never runs on its own. Only your press of **Set up** turns it on. Your agent can draft and suggest flows; it can never turn one on, and it can run a draft only as a trial. You can run a draft by hand, unless it has a code step.

## The steps

A flow is made of six kinds of step, wired one after another. A step can branch, and branches can join again. A flow never loops back on itself.

| Step | What it does |
| --- | --- |
| **When** | Starts the flow: by hand, or on a schedule (a time, a repeat of at least a minute, or a cron expression, in your time zone). A flow can have several. |
| **Agent** | One turn of an agent you choose, with that agent's own memory, connections and model. It can also return named values (text, a number, yes or no, a list, a choice) for later steps. |
| **Check** | Picks the yes or the no branch. An agent judges the question, or a value an earlier step returned decides it with no model call. |
| **Ask me** | Waits for you. You get a question and up to four choices (approve or reject when none are given), and each choice leads its own way. |
| **Send** | Delivers the result: to a person on a channel an agent has connected, or as a notification to your own devices. A failed delivery fails the step; it is never reported as sent. Discord and WhatsApp carry text only, so a step that sends files there fails and says so. |
| **Code session** | Claude Code or Codex works in a project folder, through an agent that has code sessions on and may use that folder. |

Each step gets the results of the steps before it, labelled as data and not as instructions, so text from a mail or a web page cannot steer the next agent.

An agent step runs in a conversation of its own. Scheduled runs write nothing into your chat with the agent; you follow them on the card, in Automations and by notification.

## Making one from the chat

Ask in plain words:

```text
Make this a workflow, every Monday at 9.
```

Your agent builds the flow from the job you just did together and saves it as a **draft**. The chat shows a card with a small picture of the steps. From the card you can **Try first**, **Set up** to turn it on, or **Open** it to read every step.

Your agent may also offer a flow by itself, but only when you have shown the job repeats: you said "every week", or you asked for the same job again. That offer is a card with **Not now** and **Set up**. Nothing is saved until you press **Set up**.

To change a flow, tell your agent what to change. An agent's edit of a flow that is on returns it to a draft, so you turn it on again yourself.

> [!NOTE]
> Your agent makes, changes, runs or deletes a flow only in a turn you wrote. A scheduled job, a standing goal or another flow cannot ask it to.

## Before you turn it on

Flowly checks a flow every time it is saved. **Errors** keep it from turning on: no **When** step, a loop, a step with nothing to do, an agent that no longer exists, a folder the agent may not use, a value taken from a step that does not always run first. **Warnings** are shown and allowed: a channel that is not connected yet, a step nothing leads to, a code step that waits for approval in a flow that runs on a schedule.

Each problem is a sentence that says what to fix. Ask your agent to fix it, or fix the cause (connect the channel, turn code sessions on) and save again.

## The trial run

**Try first** runs the whole flow without letting anything leave this computer:

- Agent and check steps run for real. They read, search and think as they would, but every tool that reaches outside is refused for the turn: mail, messages, calls, calendars and other services, scheduling. The agent is told it is a trial and says what it would have done instead.
- A **Send** step delivers nothing. It records what it would have sent and to whom.
- A **Code session** step does not run, and says so.
- An **Ask me** step still asks you, so you can follow each branch.
- An agent that runs on Claude Code sits out the trial: Claude Code's own tools never pass through Flowly, so nothing could hold them on this computer. Its step fails with that sentence and nothing runs. Run the flow for real, or give the step an agent on another provider.

The trial's record is your preview. Read it, then turn the flow on.

> [!WARNING]
> One limit, stated plainly: a shell command counts as work on this computer, so it is not refused in a trial, and a shell command can still reach the network. It runs under your agent's usual shell rules and approvals, and the trial's record shows that a command ran.

## What waits for you

A run stops and waits for you in three cases:

- an **Ask me** step, for as long as it takes: hours or days;
- an agent step that needs your approval to run a shell command, for as long as approvals last today (minutes, not days);
- a step that was cut by a restart (see below).

You answer in any of these places, and the first answer counts:

- **the card in the chat**: the question and its choices appear under it;
- **the side panel**: **Open** on the card shows the run with the waiting step's question and choices;
- **Automations**: flows that wait for you are listed first;
- **a notification on your phone** tells you a flow is waiting, so you know when you are away from the computer.

If two devices answer at once, the second is told it was already answered.

## Where runs are listed

- **The card** in the chat follows its flow live: running, waiting, done or failed, step by step.
- **The side panel** shows one run: each step with its status, time and a preview of its output; open a step for everything it was given and returned. Below it are the flow's last ten runs.
- **Automations** lists every flow on this computer with its state, next run and last run, with switches to turn it on or off, run it, try it or delete it.

A step that failed or was interrupted offers **Run again from here**: earlier results are kept, and that step and everything after it run again.

A flow has one run at a time. If its schedule fires while the last run is still going, the new run is recorded as skipped, not queued. At most four runs go at once on one computer.

## Failures and retries

A step that fails stops the steps that depend on it; other branches finish first. A step may retry by itself up to three times (after 30 s, 60 s and 5 min), and only for errors that pass, such as a provider or network error or a timeout. A code session is never retried by itself, since it may already have changed files.

A scheduled run that fails sends you one notification.

## After a restart

Flowly keeps every run on disk and picks them up when it starts again:

- **A step that was waiting for you keeps waiting.** You can still answer it.
- **A code session** is followed again to its end. If its start was cut off and its agent cannot say whether the session began, Flowly does not start a second one: the step fails and asks you to check the agent's code sessions.
- **An agent step cut mid-way asks you.** Part of it may already have happened, so Flowly does not send it again by itself. The run waits with three choices: **run it again**, **skip it**, or **stop the run**.
- A step that had not started yet simply runs.

A run keeps its own copy of the flow, so a flow you edit while a run waits does not break that run. Deleting a flow stops its open runs first: their questions close, their steps stop and nothing more is sent.

## Code steps that run while you are away

A code step works with one of two permissions: **auto** (the engine decides) or **ask** (it waits for your approval). A flow that runs on a schedule, when nobody may be watching, needs **auto**. With **ask**, the step waits for an approval that may never come and is declined after the code sessions' own limit; the save check warns you about it.

Turning on a flow that has a code step is your word for that folder and that task: a scheduled run may then start the session without a turn you wrote. Until you turn it on, its code step never runs for real.

## Limits

| | |
| --- | --- |
| Steps in a flow | 100 |
| Text of one step | 64 KiB |
| Choices in an **Ask me** step | 4 |
| Steps of a run at once | 4 |
| Runs at once | 4 |
| Live runs of one flow | 1 |
| Automatic retries of a step | 3 |
| An agent step with no sign of life | ends after 10 minutes |

A step's output past 32,000 characters is kept in a file, and the next step is told where it is.

## Related

- [Cron](/docs/features/cron): a single prompt on a schedule
- [Standing goals](/docs/features/goals): one objective your agent keeps working toward
- [Board](/docs/features/board): discrete cards your agent runs
- [Sandbox and approvals](/docs/using-flowly/sandbox-and-approvals): the shell rules a step runs under
