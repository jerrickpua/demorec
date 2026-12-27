# Caption demo

This example records a small order app with silent captions. It needs no voice
and no network access.

## Record

Port 8765 must be free. Run this command from `examples/captions`:

```bash
demorec record order-demo.demorec
```

The script starts `app.py`, shows the order form, sends a REST request with
`curl`, runs `verify.py` twice and returns to the browser.

| Check | Expected outcome | Why |
|-------|------------------|-----|
| `create-order` | PASS | The app stored the item and quantity that the request sent. |
| `order-discount` | FAIL | The app ignores the `discount` field. This defect is deliberate. |

The summary is FAIL. The command still exits 0, because a failed check is a
valid observation.

## Output files

| File | Content |
|------|---------|
| `order-demo.mp4` | The video with the captions and the end card |
| `order-demo.captions.srt` | The caption transcript |
| `order-demo.captions.json` | The caption timeline, check results and summary |
| `order-demo.results-*/` | The verifier result files of this run. Git ignores them. |

## Preview

Preview starts a new shell for each terminal segment, so the app does not stay
running between segments. Start it in another shell first:

```bash
python3 app.py
```

Then run:

```bash
demorec preview order-demo.demorec
```

Preview writes `order-demo.captions.json` into `.demorec_preview/`. It makes no
video.
