#!/usr/bin/env -S uv run --no-project python
"""OpenCode Go dynamic model discovery.

GETs the Go `/models` endpoint, which carries every model the subscription can
reach plus its relay metadata, and prints the list as gongga `FileModel` JSON --
one array on stdout, each element named the way the server deserialises it.

Every model is reached on the Responses face: the gateway answers the Responses
shape on `/zen/go/v1/responses` for every model id, including the ones the
catalogue tags `chat-completions`, `messages` or `generate-content`, so no
per-model face is sent. The prices are USD per 1M tokens, as the endpoint states.
"""

import json
import os
import sys
import urllib.request

BASE_URL = "https://opencode.ai"
MODELS_PATH = "/zen/go/v1/models"
ENV_NAME = "OPENCODE_API_KEY"
USER_AGENT = "gongga-harness/discovery"
TIMEOUT_SECS = 20


def modality_kind(mime):
    """Map a wire MIME/kind to gongga's non-text modality word."""
    if mime.startswith("image/") or mime == "image":
        return "image"
    if mime.startswith("video/") or mime == "video":
        return "video"
    if mime.startswith("audio/") or mime == "audio":
        return "audio"
    return None


def convert(entry):
    """Read one /models item into one gongga FileModel dict."""
    limit = entry.get("limit") or {}
    cost = ((entry.get("cost") or {}).get("text")) or {}
    input_cost = cost.get("input") or {}
    cache = input_cost.get("cache") or {}
    reasoning = (entry.get("capabilities") or {}).get("reasoning") or {}

    input_modalities = (entry.get("modalities") or {}).get("input")
    modalities = None
    if input_modalities is not None:
        modalities = []
        for mime in input_modalities:
            kind = modality_kind(mime)
            if kind is not None and kind not in modalities:
                modalities.append(kind)

    model = {
        "id": entry.get("id"),
        "name": entry.get("name") or entry.get("id"),
        "context": limit.get("context"),
        "max_output_tokens": limit.get("output"),
        "reasoning_levels": list(reasoning.get("effort") or []),
    }
    if modalities is not None:
        model["modalities"] = modalities
    # A price is three rates or none: the server's `Price` has no optional field,
    # so a partial dict fails serde and costs every model the script found, not
    # just the one without a rate. Zero is a real rate here -- the relay does sell
    # free rows -- and the server reads an all-zero price at its own equivalent
    # ratio, which is what lets a free model carry a planned prefix.
    rated = (input_cost.get("price"), cache.get("read"), (cost.get("output") or {}).get("price"))
    stated = all(
        isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate >= 0
        for rate in rated
    )
    if stated:
        model["price"] = {"input": rated[0], "cache_read": rated[1], "output": rated[2]}
    return model


def speaks_text(entry):
    """Whether the harness can drive this model at all: it answers in text.

    The catalogue also lists the relay's embeddings and its `decision` helpers
    (modalities.output = ["embedding"] / ["decision"]). They are not something a
    turn can be sent to, and the server speaks only the Responses shape, so they
    stay out of the list rather than in it as rows that fail when picked.
    """
    outputs = (entry.get("modalities") or {}).get("output") or []
    return "text" in outputs


def fetch_models(key):
    """GET the model list, returning the `data` array."""
    url = BASE_URL + MODELS_PATH
    req = urllib.request.Request(url)
    req.add_header("Authorization", "Bearer " + key)
    # The gateway's Cloudflare blocks the default urllib identity (error 1010).
    req.add_header("User-Agent", USER_AGENT)
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECS) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload.get("data") or []


def main():
    key = os.environ.get(ENV_NAME)
    if not key:
        print("no key in " + ENV_NAME, file=sys.stderr)
        return 1
    try:
        entries = fetch_models(key)
    except Exception as error:  # network or decode: the server records the failure
        print("cannot read models: " + str(error), file=sys.stderr)
        return 1
    models = [convert(entry) for entry in entries if entry.get("id") and speaks_text(entry)]
    print(json.dumps(models, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
