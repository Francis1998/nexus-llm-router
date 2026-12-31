# Image Input Guide (`image_url` parts on `POST /v1/chat/completions`)

![Image input against nexus with mock providers: a PNG answered by Claude, its audit entry, a fallback that keeps the image, a GIF that skips Gemini, and three 400s](../../assets/demo/image-input.gif)

*Recorded from a real run of [`scripts/image_input_demo.py`](../../scripts/image_input_demo.py)
with mock providers; no API key is needed to repeat it. Mock providers report the image
types and sizes they receive. They do not look at the picture.*

Ask a question about a screenshot, a chart, or a photo with the same request an
OpenAI client already sends: a message whose `content` is an array of `text` and
`image_url` parts. Nexus checks the image, routes to a model that reads images, and
translates it for that provider. Every fallback gets the image too.

Before this feature, `content` had to be a string, and a request with an array got
HTTP 422.

## Contents

- [Quickstart](#quickstart)
- [What a message may contain](#what-a-message-may-contain)
- [Why remote URLs are refused](#why-remote-urls-are-refused)
- [Limits on images](#limits-on-images)
- [What each provider receives](#what-each-provider-receives)
- [Routing and fallbacks](#routing-and-fallbacks)
- [Tokens, cost, and budgets](#tokens-cost-and-budgets)
- [Privacy, caching, and other features](#privacy-caching-and-other-features)
- [Errors](#errors)
- [Known limits](#known-limits)
- [Try it offline](#try-it-offline)

## Quickstart

Start nexus with your provider keys ([QUICKSTART.md](../../QUICKSTART.md)), or with
mock providers and no keys:

```bash
PYTHONPATH=src python scripts/serve_mock.py --port 8000
```

### curl

```bash
IMAGE=$(base64 < chart.png | tr -d '\n')
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'Authorization: Bearer local-key' -H 'Content-Type: application/json' \
  -d @- <<JSON
{
  "messages": [{
    "role": "user",
    "content": [
      {"type": "text", "text": "What does this chart show?"},
      {"type": "image_url", "image_url": {"url": "data:image/png;base64,$IMAGE", "detail": "high"}}
    ]
  }]
}
JSON
```

Output from the mock server for a 1000 x 1000 PNG, shortened:

```json
{
  "object": "chat.completion",
  "model": "gemini-3.8-flash",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "[gemini-3.8-flash] answer about 1 image(s): image/png 1000x1000"
      },
      "finish_reason": "stop"
    }
  ],
  "usage": {"prompt_tokens": 1302, "completion_tokens": 16, "total_tokens": 1318}
}
```

`tr -d '\n'` matters: some `base64` tools wrap lines, and wrapped data is refused.

### OpenAI Python SDK

```python
import base64
from pathlib import Path

from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="local-key")
image = base64.b64encode(Path("chart.png").read_bytes()).decode()
answer = client.chat.completions.create(
    model="gpt-6.2-sol",
    messages=[
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What does this chart show?"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image}"}},
            ],
        }
    ],
)
print(answer.choices[0].message.content)
```

As for any request, the routing strategy decides which model answers. To limit image
requests to certain models, send a [model group](MODEL_GROUPS_GUIDE.md) as `model`.

## What a message may contain

| `content` | Accepted in | Notes |
|---|---|---|
| A string | every role | Unchanged: same cache keys, token estimates, and audit lines as before. |
| An array of `text` parts | every role | Joined with line breaks. Identical to sending the joined string. |
| An array with `image_url` parts | `user` | Text and images keep their order. |
| Other parts (`input_audio`, `file`, `refusal`, ...) | nowhere | 400 `unsupported_value`. |

`image_url` is an object:

| Field | Value |
|---|---|
| `url` | `data:<type>;base64,<data>` with `image/png`, `image/jpeg` (`image/jpg` is read as the same), `image/webp`, or `image/gif` |
| `detail` | Optional: `auto`, `low`, `high`, or `original`. Only OpenAI has this setting; other providers do not receive it. |

## Why remote URLs are refused

`"url": "https://..."` gets a 400. Nexus accepts only images that are in the request,
for these reasons:

- **Nexus never fetches a URL.** A gateway that downloads caller-supplied addresses can
  be pointed at internal services (server-side request forgery).
- **Passing URLs through would make the result depend on the route.** OpenAI and
  Anthropic can fetch a public URL, but
  [Kimi does not support URLs](https://platform.kimi.ai/docs/guide/use-kimi-vision-model),
  and nexus sends Gemini inline data. A fallback could then lose the image.
- **An unseen image cannot be checked.** Its type, size, and cost would be unknown
  before dispatch, and the picture behind a cached URL can change.

Download the image in your application and send the bytes.

## Limits on images

Every limit is checked before a provider is called. They are fixed, and each comes from
the strictest provider, so no route refuses a request within them because of its size.

| Limit | Value | Source |
|---|---|---|
| Images per request | 20, over all messages | Anthropic applies a stricter size limit above 20 |
| One image | 5 MiB decoded | Anthropic: 10 MB base64-encoded |
| All images together | 12 MiB decoded (16 MiB as base64) | Leaves room for text in the next limit |
| Base64 images, text, and tools together | 19,000,000 bytes | Gemini: 20 MB for the whole request with inline data |
| Side length | 8,000 pixels | Anthropic |
| Area | 30,000 patches of 32 x 32 pixels, about 30 megapixels | OpenAI |
| Frames | 1 | OpenAI refuses animations; Kimi bills them as video |

Number and total size are checked before any image is decoded. Python code that builds a
`RouterRequest` itself gets a `ValidationError` for the same totals.

Nexus has no limit on the size of a request body as such, for text or images. Set one on the
reverse proxy in front of it; 20 MB is enough for every request with images.

Conversation history counts: a client that resends earlier images with every turn sends
them all again.

A GIF counts as one frame when it holds one image block, whatever its timing data says.

Nexus also checks that the base64 is strict (standard alphabet, correct padding, no line
breaks), that the file signature matches the declared type, and that the header holds a
width and height. It does not decode the picture, so a file damaged after its header is
found by the provider.

## What each provider receives

| Provider | Part sent | Types | Vendor documentation |
|---|---|---|---|
| OpenAI, without tools | Chat Completions `image_url` with a data URL and `detail` | PNG, JPEG, WebP, GIF | [Images and vision](https://developers.openai.com/api/docs/guides/images-vision) |
| OpenAI, with tools | Responses API `input_image` next to `input_text` | same | [Images and vision](https://developers.openai.com/api/docs/guides/images-vision) |
| Anthropic | `image` block with a `base64` source | PNG, JPEG, WebP, GIF | [Vision](https://platform.claude.com/docs/en/build-with-claude/vision) |
| Gemini | `inlineData` with `mimeType` and `data` | PNG, JPEG, WebP | [Image understanding](https://aistudio.google.com/docs/image-understanding), [`Part`](https://ai.google.dev/api/caching) |
| Kimi | `image_url` with a data URL | PNG, JPEG, WebP, GIF | [Vision models](https://platform.kimi.ai/docs/guide/use-kimi-vision-model) |

OpenAI documents image input on both of its APIs. Nexus already sends requests without
tools to Chat Completions and requests with tools to the Responses API, and images follow
that rule. Text parts that hold only white space are left out next to an image, because
Anthropic refuses blank text blocks.

## Routing and fallbacks

The strategy ranks models as usual. Nexus then keeps the models that satisfy both rules:

1. The capability data lists `vision` for the model (`nexus.capabilities` in
   [`GET /v1/models`](MODELS_API_GUIDE.md)). Every model of the default catalog has it.
2. The provider takes every image type in the request. A GIF therefore skips Gemini.

Models that the strategy chose and this check skipped are named in `router.rationale`
(`...; image input skipped gemini-4-carbon`). When none is left, the answer is a 400
`image_input_unsupported` and no provider is called. Images are never dropped to make a
request fit. This applies to every strategy and to model groups.

A virtual key with a model list works slightly differently. When the strategy chose a model
the key may not use, other models of the key take its place, and those that can serve the
request come first. Otherwise nexus never adds a model that the strategy did not choose.

The [`multimodal-input-prefer`](MULTIMODAL_INPUT_PREFER_GUIDE.md) strategy applies the same
two rules when it ranks models, so it puts models that can read the images first.

If you run your own model catalog, declare the capability with
`router.capability_catalog.upsert("my-model", {"vision", "tools"})`. A custom adapter must
read `ChatMessage.parts` and return `True` from `supports_image_input`; until it does,
image requests skip it.

## Tokens, cost, and budgets

Providers bill an image as input tokens that depend on its size in pixels. Before
dispatch, nexus adds the largest of these three numbers per image to the prompt estimate:

| Provider rule | Tokens |
|---|---|
| [OpenAI](https://developers.openai.com/api/docs/guides/images-vision#calculating-costs) | 1.2 x `ceil(width / 32)` x `ceil(height / 32)` |
| [Anthropic](https://platform.claude.com/docs/en/build-with-claude/vision#evaluate-image-size) | `ceil(width / 28)` x `ceil(height / 28)` |
| [Gemini 3 and 4](https://aistudio.google.com/docs/media-resolution#token-counts) | 1,120 |

| Image | Added to the estimate | Documented bill |
|---|---|---|
| up to about 900 x 900 | 1,120 | Gemini 1,120; the others less |
| 1000 x 1000 | 1,296 | Claude 1,296 |
| 1920 x 1080 | 2,691 | Claude 2,691 |
| 4000 x 3000 | 15,444 | OpenAI 14,100 at full size, Claude at most 4,784, Gemini 1,120 |

One number is used for all models because the estimate is made before a model is chosen.
It is deliberately high: providers shrink large images, and `detail: "low"` or `"high"`
makes OpenAI shrink them further, which nexus does not subtract. A nearly spent budget can
therefore refuse a large image that would have fitted. Send smaller images to avoid that.

The estimate drives the budget cap, virtual-key budgets, and strategies that look at
prompt length. The amount recorded afterwards is the usage the provider reports.

Two assumptions to know about:

- **Kimi publishes no formula**, only an
  [endpoint that counts tokens](https://platform.kimi.ai/docs/api/estimate). Nexus uses the
  same number for Kimi, without a vendor guarantee that it is an upper bound.
- **OpenAI's sizing table lists `gpt-6-astra`**, not its successors. Nexus applies the same
  rule to every GPT-6.x model.

## Privacy, caching, and other features

- **Records.** The audit line of a request gets an `images` list with type, size in bytes,
  and SHA-256 of each image. Image data is not written to the audit log, the application
  log, traces, the idempotency store, or error messages. The digest identifies a file you
  already have; it does not reveal the picture.
- **PII scrubbing** redacts the text parts, also when an image splits a phone number or
  address. In that rare case the redacted text is sent first and the images follow in order,
  because the match belongs to several text parts. Scrubbing does not read images: names, faces, and
  photo metadata such as GPS coordinates go to the provider unchanged. Remove them before
  you send the image if that matters.
- **Prompt-injection checks** read the text parts only. Text inside a picture can carry
  instructions; treat the answer accordingly.
- **Response cache.** The key contains the SHA-256, type, `detail`, and position of every
  image, so another picture is never answered from the cache. The
  [fuzzy cache](SEMANTIC_FUZZY_CACHE_GUIDE.md), a Python class that matches similar text,
  neither stores nor answers requests with images.
- **Idempotency.** `Idempotency-Key` works as for text: the same key returns the stored
  answer, whatever the body holds.
- **Registered prompts.** Templates hold text. Send `prompt_id` together with a user
  message that carries the image. The preview endpoint `/v1/prompts/{id}/render` shows text
  only and refuses images in `extra_messages` with a 400.
- **Tools and `response_format`** can be combined with images; the model must support both.
- **Streaming.** With `stream: true` the answer arrives in one text chunk, as for tool
  requests, so a routing error is an HTTP error and not an event inside the stream.

## Errors

All of these are HTTP 400 with OpenAI's `{"error": {...}}` body. `param` names the part, or
`messages` when no single part is at fault.

| `code` | Example message |
|---|---|
| `invalid_value` | `Invalid value for 'messages[0].content[1].image_url.url': declared as image/jpeg, but the data is image/png.` |
| `invalid_value` | `Invalid 'messages': at most 20 images are accepted, got 21.` |
| `unsupported_value` | `Invalid value for 'messages[0].content[1].image_url.url': remote image URLs are not supported (nexus never downloads them); send the image as a base64 data URL.` |
| `unsupported_value` | `Invalid value for 'messages[0].content[0].type': unsupported content part type ('input_audio'); send 'text' or 'image_url' parts.` |
| `image_input_unsupported` | `no model in the routing decision accepts image/gif input (failover-priority chose gemini-4-carbon)` |

When the provider itself refuses the request (a damaged file, a content policy) with 400,
413, or 422, nexus returns that status without trying a fallback. As for text requests, the
body is then `{"detail": "..."}`, with no `code` or `param`.

## Known limits

- **Chat Completions only.** `/v1/messages` and `/v1/responses` still refuse images with a
  400, so images pasted into Claude Code are not routed.
- **No images in `system`, `assistant`, or `tool` messages.**
- **Older OpenAI models are skipped.** Images go to GPT-6.x and to the few earlier models
  with the same token rule (`_IMAGE_MODELS` in `src/adapters/openai.py`), because the
  estimate does not cover the others.
- **Animated PNG files are not detected** and are sent as ordinary PNGs.
- **No size setting.** The limits above cannot be changed by configuration.

## Try it offline

```bash
export PYTHONPATH=src OTEL_SDK_DISABLED=true
python scripts/image_input_demo.py
python scripts/image_input_demo.py --gif assets/demo/image-input.gif
```

The script starts the app with mock providers in a temporary directory, sends generated
images, checks every answer, and prints the transcript shown at the top. The mock for Kimi
always fails, to show that the fallback keeps the image.
