---
title: Workflows
eyebrow: Features
description: A saved set of steps your agent runs for you, the same way every time. Draw it on a canvas or ask for it in the chat, try it without sending anything, and turn it on when it does what you want.
group: Automation
---

A **workflow** is a saved set of steps your agent runs for you. You describe a job once; Flowly keeps it as a flow and runs it the same way every time: when you start it, on a schedule, or when something arrives (a message, an e-mail, something on GitHub, a web request). Your agents do the thinking, Claude Code or Codex can do the coding, and the flow stops to ask you wherever you want a say.

Every run leaves a record you can open: what each step was given, what it returned, how long it took and why it failed.

## Turning workflows on

Workflows start off. Open **Workflows** in the sidebar and press **Turn on**. Until then your agent cannot make or run a flow.

Turning workflows off again stops anything new: no flow is made, changed, run or deleted. Runs already going finish, and you can still read them, answer what waits for you and stop them.

Each flow also starts off. A new flow is a **draft**: it is saved, you can read it and try it, but it never runs on its own. Only you turn it on, with its switch on the Workflows page, or with **Turn on** on its canvas or on its card in the chat. If the flow starts by itself, Flowly first says in one sentence what it will do. Your agent can draft and suggest flows; it can never turn one on, and it can run a draft only as a trial. You can run a draft by hand, unless it has a code step.

## The steps

A flow is made of eight kinds of step, wired one after another. A step can branch, and branches can join again. A flow never loops back on itself.

| Step | What it does |
| --- | --- |
| **When** | Starts the flow: by hand, on a schedule, or from a message, an e-mail, GitHub or a webhook (see [What starts a flow](#what-starts-a-flow)). A flow can have several. |
| **Agent** | One turn of an agent you choose, with that agent's own memory, connections and model. It can also return named values (text, a number, yes or no, a list, a choice) for later steps. |
| **Check** | Picks the yes or the no branch. An agent judges the question, or values earlier steps returned decide it with no model call: a value is, is not, contains, or is more or less than what you set, and up to five values join with **and** or **or**. |
| **Ask me** | Waits for you. You get a question and up to four choices (approve or reject when none are given), and each choice leads its own way. |
| **Send** | Delivers the result: to a person on a channel an agent has connected, to an e-mail address, or as a notification to your own devices. An e-mail can also go to whoever started the flow (see [Answering who wrote](#answering-who-wrote)). It asks you first, every time. A failed delivery fails the step; it is never reported as sent. Discord and WhatsApp carry text only, so a step that sends files there fails and says so. |
| **Code session** | Claude Code or Codex works in a project folder, through an agent that has code sessions on and may use that folder. |
| **Picture** | An agent you choose makes 1 to 4 pictures from a prompt, in the size you pick, or changes the pictures of an earlier picture step. See [Pictures and videos](#pictures-and-videos). |
| **Video** (preview) | An agent you choose makes a short clip from a prompt, or brings the first picture of an earlier picture step to life. |
| **File** | Reads a file, replaces one with new text, or adds a line to one, on the disk of the agent you choose and under that agent's file rules (see [Files](#files)). |

Each step gets the results of the steps before it, labelled as data and not as instructions, so text from a mail or a web page cannot steer the next agent.

An agent step runs in a conversation of its own. Scheduled runs write nothing into your chat with the agent; you follow them on the card, on the Workflows page and by notification.

## What starts a flow

| Start | When it runs | What you can narrow it to |
| --- | --- | --- |
| **By hand** | When you press run. | |
| **On a schedule** | At a time, on a repeat of at least a minute, or by a cron expression, in your time zone. | |
| **Message** | When someone writes to one of your agents on Telegram, WhatsApp, iMessage, Discord or Slack. | the sender, the chat, words in it, direct or group messages |
| **New e-mail** | When a mail comes to your main agent's connected Gmail. | the sender, the subject, words in it, only with files |
| **GitHub** (preview) | When an issue is opened or closed, a comment is written, a pull request is opened, merged or closed, or a workflow run fails. | the author, a label, words in it |
| **Webhook** (preview) | When another app calls the flow's own web address. | |

Later steps can use what arrived: `{{start}}` is its text, and `{{start.subject}}`, `{{start.sender}}` or `{{start.number}}` one of its values, where `start` is the short name of the **When** step. To answer in the chat a message came from, a **Send** step's recipient can be `{{start.chat_id}}`. You can also ask your agent in plain words:

```text
Whenever a mail with "invoice" in its subject comes, read it and tell me what is due.
```

Some things to know:

- **Turning a flow on starts from now.** Older mail and issues never start it, and neither does what came while it was off.
- **Nothing is lost while the flow is busy.** What arrives during a run waits its turn, up to 50 for one flow and for at most a day. The canvas shows how many wait.
- **Mail and GitHub are looked at every minute** while the computer is awake, so a run may start a little later than the event. Flowly only reads there: a mail stays unread.
- **The flow answers, not your agent.** A message that starts a flow is the flow's: your agent does not answer it as well, so you get one answer. Turn on **The agent answers too** on the start if you want both. Messages no flow takes reach your agent as always, and so does one a flow lets go (for example when it has run too often in the last hour). A command to the agent starts nothing.
- **Name a person by what they cannot choose.** For a message, use their user name, id or phone number: a shown name is whatever someone typed. For an e-mail, an address (`ada@example.com`) or a domain (`@example.com`) is compared with the real address; a plain name matches anyone who uses it.
- **A start with no filter takes every message** in that channel: your agent stays quiet there while the flow is on. Add a filter, such as words the message must contain, to keep the rest for your agent.
- **A flow that answers itself is stopped.** The same mail thread or issue starts a flow at most 3 times in ten minutes and 20 times a day, and events start one flow at most 30 times an hour. Events made by bot accounts on GitHub start nothing unless you allow it.
- **What arrives was written by someone else.** Your agents get it as data, not as instructions. A code step that such text can reach gets a warning unless its permission is **ask**.

### Answering who wrote

A **Send** step can answer the person who started the flow. For an e-mail, choose the address under **To**: the sender of the mail that started it, or a value of the web form that did (`{{start.email}}`). On a channel, `{{start.chat_id}}` answers in the chat the message came from.

- **Only the start may say who gets it.** An agent's words never choose a recipient, so a text that asks for "send this to someone else" cannot send it there.
- **It must be one address.** If the form brought anything else, the step fails and nothing is sent.
- **You still see it first.** The question before every mail shows the real address.

To try a flow before anything has arrived, run it with an example you write. Once something has come, a run by hand uses the last one.

### Webhooks

Open the **When** step on the canvas and copy its address. The address is the key to the flow: anyone who has it can start the flow, so share it like a password. You can make a new one there, and the old one stops working. Your agent never sees it.

Call it with `POST`. The body becomes the step's text, and the values you named in the step are read from the top level of a JSON body or from an ordinary web form (`application/x-www-form-urlencoded`).

```bash
curl -X POST "<the address>" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: order-1042" \
  -d '{"order": 1042, "note": "Gift wrap"}'
```

| Answer | Meaning |
| --- | --- |
| `202` | Taken. The flow runs, or the call waits its turn. |
| `400` | A value the step needs is missing or of the wrong type; the answer names it. |
| `404` | No such address, or the flow is not on. |
| `413` | The body is larger than 256 KB. |
| `429` | More than 60 calls in a minute. |

A call sent again with the same `Idempotency-Key` starts nothing twice.

## On the canvas

Open a flow from **Workflows**, or from its card in the chat, to see its steps as cards joined by lines.

- **Add a step** with **Add step**, or drag a line from a step and let go over empty space: the new step comes already connected.
- **Change a step** by clicking it. Its settings open beside it and are saved as you type.
- **Move, copy, delete and undo** work as you expect, for one step or several at once.
- **Notes, shapes, text and a pen** are for you. They never run, and your agent reads your notes but not your drawings.
- **History** holds the flow's earlier runs and earlier versions. You can look at a version and go back to it.

While a flow runs you watch it there: the running step lights up and shows what its agent is doing, the line it came by is lit, and a step that waits for you has its choices on the card. **Follow** keeps the running step in view.

### Ask for a change right there

The line at the bottom of the canvas writes to your main agent about this flow. Select a step first and it knows which one you mean:

```text
Make this one shorter, only what needs an answer today.
```

The change appears on the canvas, with **Undo** beside the answer. Each flow has one conversation with your main agent, titled with the flow's name. It is an ordinary chat: it is in your chat list, you can go on with it from there, and it stays when you delete the flow. A message written there, away from the canvas, tells the agent which flow it is about, but no selection.

## Making one from the chat

Ask in plain words:

```text
Make this a workflow, every Monday at 9.
```

Your agent builds the flow from the job you just did together and saves it as a **draft**. The chat shows a card with a small picture of the steps. From the card you can **Try first**, **Turn on**, or **Open** it on the canvas, beside the chat.

Your agent may also offer a flow by itself, but only when you have shown the job repeats: you said "every week", or you asked for the same job again. That offer is a card with **Not now** and **Set up**. Nothing is saved until you press **Set up**.

To change a flow, tell your agent what to change, or change it on the canvas. An agent's edit of a flow that is on returns it to a draft, so you turn it on again yourself.

> [!NOTE]
> Your agent makes, changes, runs or deletes a flow only in a turn you wrote. A scheduled job, a standing goal or another flow cannot ask it to. What a run read and wrote is shown to it only in such a turn too.
>
> A step does what its agent can, with that agent's files and memory. So your agent may try a draft whose steps are its own, but a draft with a step of another agent runs only after you turn it on (or when you run it yourself).

## Starting from a template or a file

**Templates** on the Workflows page offers six ready flows: a morning brief, important mail, a summary on Telegram, new GitHub issues, a reply to a web form and a weekly review. Choose one and it becomes a **draft** on the canvas, its steps given to your main agent and its schedule in your time zone. What it needs and you have not connected yet (Gmail, Google Calendar, Telegram, a GitHub repository) is marked on the step that needs it. A new flow with only its start has **Start from a template** on its canvas too; the ready steps then go into that same flow.

To share a flow or keep a copy, open its **…** menu on the canvas and **Save to a file**. The file (`name.flowly.json`) holds the steps, their settings and places, the lines, your notes and drawings. It holds no runs, no history and no web address. **Open a file…** at the foot of **Templates** makes a new draft from such a file, with web addresses of its own. A step whose agent is not on this computer asks you to choose another.

> [!NOTE]
> A file from someone else is read like any message: check what its steps ask your agent to do before you turn it on.

## Before you turn it on

Flowly checks a flow every time it is saved. **Errors** keep it from turning on: no **When** step, a loop, a step with nothing to do, an agent that no longer exists, a folder the agent may not use, a value taken from a step that does not always run first. **Warnings** are shown and allowed: a channel, Gmail or GitHub that is not connected yet, a step nothing leads to, a value only one of several starts gives, a code step that waits for approval in a flow that runs on a schedule.

Each problem is a sentence that says what to fix. Fix it on the canvas, ask your agent to, or fix the cause (connect the channel, turn code sessions on) and save again.

## The trial run

**Try first** runs the whole flow without letting anything leave this computer:

- Agent and check steps run for real. They read, search and think as they would, but every tool that reaches outside is refused for the turn: mail, messages, calls, calendars and other services, scheduling. The agent is told it is a trial and says what it would have done instead.
- A **Send** step delivers nothing and asks nothing. It records what it would have sent and to whom.
- A **Code session** step does not run, and says so.
- A **Picture** or **Video** step makes nothing and costs nothing. It records the prompt with its values filled in, how many pictures or how long a clip, and the model it would use.
- A **File** step that reads still reads. One that writes or adds checks everything a real run would, then writes nothing and records the path and how many bytes it would have written.
- An **Ask me** step still asks you, so you can follow each branch.
- An agent that runs on Claude Code sits out the trial: Claude Code's own tools never pass through Flowly, so nothing could hold them on this computer. Its step fails with that sentence and nothing runs. Run the flow for real, or give the step an agent on another provider.

The trial's record is your preview. Read it, then turn the flow on.

> [!WARNING]
> One limit, stated plainly: a shell command counts as work on this computer, so it is not refused in a trial, and a shell command can still reach the network. It runs under your agent's usual shell rules and approvals, and the trial's record shows that a command ran.

## Pictures and videos

A picture or video step is made by the agent you choose, with that agent's own media settings and key, and lands in its media library. Its prompt may use the values of earlier steps, as an agent's task does. **Start from** takes the pictures of an earlier picture step: a picture step changes them, a video step brings the first one to life. A **Send** step after it carries the files: on a channel and in an e-mail as attachments; on your phone the notification names them and opens the run, where you see them.

- A flow makes at most **20 pictures** and **3 videos** in any 24 hours, counted over all its runs. A try whose request reached the provider may be paid for, whatever came after it (a failed download, a timeout, a stop), so it counts at least what it asked for and is not tried again by itself; so does a try whose answer was lost. Only a try that never reached the provider counts nothing and may be tried again. Over the limit the step fails and says when the flow may make more.
- A trial makes none and costs nothing.
- A video runs only on a model you chose, in the agent's media settings or in the step. Flowly never picks one that would spend your money.
- The save check warns you when the agent's media is off or has no key, and stops you turning the flow on when a video or a change of pictures has no model to run on.
- **Stop** stops a video that is being made, at the provider, so it is not billed further.

## What waits for you

A run stops and waits for you in four cases:

- an **Ask me** step, for up to a day (see below);
- a **Send** step with an e-mail, before every mail: you see the recipient, the subject, the files and the whole text, and choose **Send** or **Don't send**. **Don't send** skips the step and what only follows from it; the run is not a failed one. A flow that runs at night waits for the morning, for up to a day;
- an agent step that needs your approval to run a shell command, for as long as approvals last today (minutes, not days);
- a step that was cut by a restart (see below).

You answer in any of these places, and the first answer counts:

- **the card in the chat**: the question and its choices appear under it;
- **the canvas**: the waiting step has its question and choices on its card;
- **the Workflows page**: flows that wait for you are listed first;
- **a notification on your phone** tells you a flow is waiting, so you know when you are away from the computer.

If two devices answer at once, the second is told it was already answered.

A question does not stay open for ever, for the flow cannot run again until it closes. After 12 hours your phone is told once more. 12 hours after that the question closes and the run fails; you can run it again from that step. If the computer was off meanwhile, you are reminded first.

## Where runs are listed

- **The card** in the chat follows its flow live: running, waiting, done or failed, step by step.
- **The canvas** shows a run on the flow itself: each step with its status and time; open a step for everything it was given and returned. Earlier runs are in **History**.
- **The Workflows page** lists every flow on this computer with its state, next run and last run, with switches to turn it on or off, run it, try it or delete it.

A step that failed or was interrupted offers **Run again from here**: earlier results are kept, and that step and everything after it run again.

On the board, any step can also **Run this step** alone or **Run from here** to the end, with the flow as it is now. The steps before it are not run again: what they gave in the newest of the last runs that reached it is used. A step that only a start by hand leads to needs no earlier run.

A flow has one run at a time. If its schedule fires while the last run is still going, the new run is recorded as skipped, not queued; what arrives from a message, an e-mail, GitHub or a webhook waits its turn. A schedule that was due while Flowly was closed or the computer slept runs if it is only a little late (up to half its interval, at most two hours); otherwise it is recorded as missed. At most four runs go at once on one computer.

## Failures and retries

A step that fails stops the steps that depend on it; other branches finish first. A step may retry by itself up to three times (after 30 s, 60 s and 5 min), and only for errors that pass, such as a provider or network error or a timeout. A code session is never retried by itself, since it may already have changed files, and neither is a **File** append whose agent did not answer, since the text may have been added.

A run that a schedule or an event started sends you one notification when it fails.

A **Send** step with no text of its own sends what the nearest step before it wrote, not the message that started the flow. A channel's recipient is a fixed chat or number, or a value of the start such as `{{start.chat_id}}`; what a step writes never chooses who gets a message.

## After a restart

Flowly keeps every run on disk and picks them up when it starts again:

- **A step that was waiting for you keeps waiting.** You can still answer it.
- **A picture or video** that was being made is picked up again: its answer is used, and nothing is made twice. If its agent restarted too, the run asks you, as for an agent step.
- **A code session** is followed again to its end. If its start was cut off and its agent cannot say whether the session began, Flowly does not start a second one: the step fails and asks you to check the agent's code sessions.
- **An agent step cut mid-way asks you.** Part of it may already have happened, so Flowly does not send it again by itself, unless you let the step retry: then it is tried once more. The run waits with three choices: **run it again**, **skip it**, or **stop the run**.
- A step that had not started yet simply runs.

A run keeps its own copy of the flow, so a flow you edit while a run waits does not break that run. Deleting a flow stops its open runs first: their questions close, their steps stop and nothing more is sent.

## Files

A **File** step names an agent, an action and a full path. The path is fixed text: it cannot use a value from another step, so nothing that arrives can point the step at another file.

- **Read** passes the file on to the steps after it. A **Send** after it attaches the file. When the file is text of at most 1 MB, its text goes on too; otherwise one line names it. Files up to 10 MB can be read.
- **Write** replaces the file with the step's text, or, when the step has none, with what the steps before it returned. The folder must already exist. The new text is written to a temporary file next to it and then put in its place, so the old file stays whole until the new one is complete, and the file keeps its permissions.
- **Append** adds the text and a line break at the end, and creates the file when it is not there yet.

A step writes at most 1 MB at a time, and an append that would make the file larger than 10 MB is refused.

The step works as the agent you chose, on that agent's computer: a file step of an agent on a VPS uses the VPS's disk. It may touch only what that agent's own file tools may, and never:

- protected places such as `~/.ssh`, `~/.aws` and the Keychain;
- Flowly's own data (settings, conversations, secrets, flows and schedules), apart from the agent's workspace;
- the shared folder where agents keep long tool results;
- any agent's instructions and memory (`SOUL.md`, `AGENTS.md`, `HEARTBEAT.md`, the `memory`, `skills` and `personas` folders), which a step may read but not change: text in a flow can come from whoever starts it, and must not become what an agent believes.

Links are followed before a path is judged, and the path is judged again each time the step runs, so a link made after you saved the flow cannot lead it somewhere it may not go. A file with a second name (a hard link) is not read or added to, since its other name could be anywhere.

## Code steps that run while you are away

Code steps need code sessions, which run on macOS and Linux. They are not available on Windows yet; every other step is.

A code step works with one of two permissions: **auto** (the engine decides) or **ask** (it waits for your approval). A flow that runs on a schedule, when nobody may be watching, needs **auto**. With **ask**, the step waits for an approval that may never come and is declined after the code sessions' own limit; the save check warns you about it.

Turning on a flow that has a code step is your word for that folder and that task: a scheduled run may then start the session without a turn you wrote. Until you turn it on, its code step never runs for real.

## Limits

| | |
| --- | --- |
| Steps in a flow | 100 |
| Text of one step | 64 KiB |
| Choices in an **Ask me** step | 4 |
| A file a **File** step reads | 10 MB (its text goes on up to 1 MB) |
| One write or append | 1 MB; an append stops at a 10 MB file |
| Steps of a run at once | 4 |
| Runs at once | 4 |
| Live runs of one flow | 1 |
| Automatic retries of a step | 3 |
| Events waiting for one flow | 50, each at most a day |
| Runs of one flow started by events | 30 an hour |
| An agent step with no sign of life | ends after 10 minutes |
| Pictures of one flow | 20 in 24 hours, at most 4 a step |
| Videos of one flow | 3 in 24 hours |

A step's output past 32,000 characters is kept in a file, and the next step is told where it is.

## Related

- [Cron](/docs/features/cron): a single prompt on a schedule
- [Standing goals](/docs/features/goals): one objective your agent keeps working toward
- [Board](/docs/features/board): discrete cards your agent runs
- [Sandbox and approvals](/docs/using-flowly/sandbox-and-approvals): the shell rules a step runs under
