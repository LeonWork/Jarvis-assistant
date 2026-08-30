# GPT-first live validation

Run this after the OpenAI account has API credits. None of these checks should
require changing the code again.

## 1. Confirm configuration

Keep both keys in `.env`; OpenAI is primary and Anthropic is the fallback:

```dotenv
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
JARVIS_LLM_PROVIDER=openai
```

Optional model overrides are `JARVIS_MODEL_COMPLEX`, `JARVIS_MODEL_SIMPLE`, and
`JARVIS_MODEL_FAST`. The defaults are already GPT models.

## 2. Restart Jarvis

```bash
/bin/bash $JARVIS_DIR/jarvis_ctl.sh restart
```

Open the local server at [http://localhost:8000](http://localhost:8000).

## 3. Validate primary paths

Use harmless, observable requests in this order:

1. Conversation: ask “What model family is handling this response?” and verify
   the server log identifies a `gpt-` model.
2. Fast model: send an ordinary intent such as “remember I need to call Daniel
   tomorrow”; verify there is no OpenAI primary error in the log.
3. Web search: ask for today’s weather or another current fact.
4. Vision: ask Jarvis to describe the current screen.
5. Self-coder, read-only: ask it to explain one existing module without edits.
6. Semantic memory: state a harmless preference, allow the background worker to
   store it, then confirm there is no semantic-memory fallback warning.
7. Browser-use: run a read-only browse/search task that cannot submit a form.
8. Computer Use: run a safe navigation task. Confirm it takes a screenshot,
   performs the action, and leaves destructive confirmations intact.
9. Deep research: run one narrow research query and check the returned provider
   is `openai`.

## 4. Validate fallback once

Temporarily use an invalid OpenAI key in a separate shell or test process, not in
the persistent `.env`, and issue a harmless text request. It should return via a
Claude model and log an `OpenAIPrimaryError`. Restore the valid key immediately.

Do not test fallback with a destructive desktop action.
