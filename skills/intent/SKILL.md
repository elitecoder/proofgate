---
name: intent
description: Write the Intent block before changing anything. Use at the start of a fix, feature, or tool change, or when the user invokes /proofgate:intent. States the goal, the smallest change, what is out of scope, and the target.
---

# intent

Write the Intent block for the work in `$ARGUMENTS` before you change any file.

## 1. Ask first when it is unclear

When the goal or the target is unclear and the person is present, ask one question and wait for the answer.

## 2. Write the block

Print the empty block with `pg-ready --intent-template`, then fill in every field:

```
## Intent
<!-- proofgate:intent v1 -->
- Goal: <the problem to solve, one line>
- Smallest change: <the least that meets the goal>
- Out of scope: <what this will not touch>
- Target: <repository> into <base branch>
- Confirmed: yes | assumed
<!-- /proofgate:intent -->
```

- A tool may write the block for you, for example a startup script that prints it as the first step of the work. It counts once it's on the record, in your reply, a file you write, or the tool's output in your own session, before the first edit. A block a helper prints, a test prints, or a run in a scratch folder prints isn't your intent.
- Write the block before your first edit to any file under work. `pg-ready` checks the timing in code: a block written after the work started is marked late, reads as `Confirmed: assumed`, and adds a note that holds nothing.
- Mark `Confirmed: yes` only when the person confirmed the block in this session. Otherwise mark `Confirmed: assumed`. `pg-ready` counts `yes` only when a person's message follows the block in the record.
- Keep each field to one line.
- Write the goal as what a person using the change will do and see. `pg-ready` reads it as the user's expectation and compares it with what was actually run.

## 3. Put it where reviewers read it

- Put the block in your first reply.
- Once a pull request exists, put the block in its text.
- When the goal, scope, or target changes, update the block in both places.
