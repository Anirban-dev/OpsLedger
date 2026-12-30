# Failure log

Raw facts recorded while building, as source material for the README post-mortem. `run-1-offline-31-of-35.json` is the untouched first run.

## Run 1: 31 of 35 (offline planner, hybrid search)

### `unknown-brazil`: answered a question the documents don't cover
- Asked "How long does delivery to Brazil take?". The agent quoted SHP §1 (India and EU delivery times) as if it answered the question, and escalated nothing.
- Cause: retrieval scored SHP §1 as a strong match on "delivery" and "take". Nothing noticed that "Brazil" appears in no document.
- Change: `KnowledgeBase.is_strong()` in `app/kb.py`. If the question contains a capitalised name that is not in the document vocabulary, the match counts as weak and the agent abstains.

### `multi-new-reason`: ignored the changed request
- Turn 2 was "OK, forget the defect. I just changed my mind, so return it." The agent treated it as a defect claim again and prepared no refund.
- Cause: `_REASONS` in `app/planner.py` is first-match-wins, and "defect" was listed before "changed my mind".
- Change: added a `chang\w* (my|our|their|his|her) mind` rule above the defect rule.

### `multi-decline`: did not understand "we changed our mind"
- Cause: the pattern only allowed "my" and "their".
- Change: the same new rule covers "our", "his" and "her".

### `multi-bad-id-then-fixed`: forgot the reason
- "Refund ORD-9999, it never arrived" then "Sorry, I meant ORD-1019". The agent asked for the reason again.
- Cause: the not-found branch returned without saving that it was waiting for an order ID.
- Change: that branch now sets `slots["waiting_for"] = "order_id"`, so the reason carries over.

After these changes: 35 of 35 on the same setup.
