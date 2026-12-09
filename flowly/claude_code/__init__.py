"""Claude Code as an agent's engine, on the person's own Claude plan.

Anthropic's rules for running Claude Code inside another product
(https://code.claude.com/docs/en/legal-and-compliance, "Can customers offer
Claude Code in their products?" and "Authentication and credential use")
shape everything in this package:

* Flowly runs the person's installed, unmodified ``claude`` program. It never
  passes ``--bare`` or any permission bypass.
* The sign-in belongs to Claude Code and completes through its own
  ``claude auth login``. Flowly never reads, copies, logs or stores a Claude
  credential, and never relays a sign-in code or URL.
* Usage is the person's own, on their own plan. Flowly never pays for,
  resells or meters it, and the engine is off on a cloud computer.
"""
