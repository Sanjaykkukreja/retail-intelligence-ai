# Agents learn from corrections in the chat

Nobody trains a model by hand, and there is no "teach" button. Learning happens in the conversation:

1. **The owner pushes back** in Ask an agent, or when asking an agent on an issue. For example: "did you check the
   open PO?" or "Dermalab is our contract manufacturer".
   - The agent checks again with its tools and gives the corrected answer. Its instructions tell it not to defend the
     earlier one.
   - A cheap model call (Haiku) then reads the exchange and saves one **lesson**: a short rule or fact.
2. **The agent catches a gap itself**, in its own earlier answer or in a standard check. It ends its answer with
   "Lesson: ...", and that line is saved the same way.
3. **Every agent applies every active lesson** from the next answer. The same question asked again, in a new
   conversation or of another agent, comes out right without a new build.
4. **The chat shows what was learned:** "Learned: ... Every agent applies this from the next answer." The same
   appears on the issue page after a follow-up on an issue. Each issue keeps one conversation, so a follow-up is read
   against the earlier reply.

## Two kinds of lesson

| Scope | Example | Where it goes |
|---|---|---|
| This business | "Dermalab is our contract manufacturer" | Stays in this client's memory |
| Product gap | "Check open purchase orders before advising a new order" | Used straight away, **and** queued for the common build so every client gets it |

- Once a build handles a product gap, mark it **built**. It then leaves the prompt, because the code now does it.
- A lesson that is wrong can be **forgotten**.
- A repeated lesson is counted, not duplicated. The count shows what matters most.
- Lessons survive Reset demo.

## Agents and data → Learning

This tab shows:
- every lesson, with its status;
- counts: in use, about this business, queued for the build;
- buttons: Forget, Keep for this business only, Mark built, Use again;
- **Download the build queue** (`build_queue.md`): the product gaps, most repeated first. Bring it to the next build
  session.

## The loop

| How often | What happens |
|---|---|
| Daily | The owner corrects in the chat. The agents apply it at once. |
| Weekly | Review the Learning tab: forget the wrong lessons, and keep facts about this business for this business only. |
| Each build | The build queue becomes common code with a test, and those lessons are marked built. |

## Limits

- Lessons are instructions to the AI. They shape written answers and advice.
- Computed screens do not read lessons: the ranking in Decide this week, the tiles and the issue sizing. Those change
  only through a build. That is why product gaps are queued.
- A lesson is only as good as the correction. Review the Learning tab weekly.
