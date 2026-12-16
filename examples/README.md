# Try the action examples

Start the API, then run:

```bash
python examples/racing_agent.py --steps 8
python examples/tool_router.py
```

Both accept `--endpoint http://127.0.0.1:8010`. The router also accepts `--context`.
They call the real LLM, reject invalid/abstained outputs, and execute no external
tools. The racing example advances only a local toy state machine.

The racing loop prints proposed and applied actions separately. Independent
model decisions can conflict: in our eight-tick smoke check, the model proposed
accelerating into a tight bend once, and the deterministic guard replaced that
action with braking. This demonstrates why game rules remain authoritative;
the example is not a gameplay-quality or frame-rate benchmark.

For a real-time game integration, run inference asynchronously, retain the last
valid action while a request is in flight, and discard stale decisions using
your game's state/tick IDs. Rendering and physics should have their own clocks.
The included command-line simulation intentionally waits between decision ticks.

The tool router composes fixed nested objects and an array in Python after
scoring flat fields. It forces confirmation for ticket creation regardless of
the independently selected confirmation flag. Wire actual tools and permission
checks in your application.

## Image context

Single pass, when the sidecar serves a vision model with `DECISION_MAX_IMAGES` set:

```bash
python examples/image_context.py --single-pass --image assets/browser-demo.png \
  --endpoint http://127.0.0.1:8010
```

The image goes to `/v1/decisions` and the model scores the labels while seeing
it; nothing is generated first. Two stages, when the decision model has no
vision:

```bash
python examples/image_context.py --image assets/browser-demo.png \
  --vision-url http://127.0.0.1:8020 --vision-model vision \
  --endpoint http://127.0.0.1:8010
```

Here a vision model writes an observation and only that **text** goes to
`/v1/decisions`. Run from the repository root. `--image` accepts a local
PNG/JPEG/WebP/GIF, an HTTP(S) URL, or an image base64 data URL. Both modes print
typed scene/text classifications and timings. This is not a browser feature. See
[image setup, exact payloads, costs, and verification](../docs/image-context.md).
