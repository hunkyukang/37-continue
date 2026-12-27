import argparse
import io
import json
from pathlib import Path
import runpy
import sys
import urllib.request


def summary_open(request, opener, *arguments, **options):
    if not isinstance(request, urllib.request.Request) or request.full_url != "https://api.z.ai/api/anthropic/v1/messages":
        return opener(request, *arguments, **options)
    payload = json.loads(request.data) if request.data is not None else None
    if not isinstance(payload, dict):
        raise ValueError("Summary request payload must be an object")
    payload["thinking"] = {"type": "enabled"}
    payload["reasoning_effort"] = "low"
    headers = {"Content-Type": "application/json"}
    authorization = request.get_header("Authorization")
    if authorization is not None:
        headers["Authorization"] = authorization
    converted = urllib.request.Request("https://api.z.ai/api/coding/paas/v4/chat/completions",
                                       data=json.dumps(payload).encode("utf-8"),
                                       headers=headers)
    with opener(converted, *arguments, **options) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("Summary response must be an object")
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("Expected a nonempty summary choices list with an object")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ValueError("Summary message must be an object")
    usage = result.get("usage", {})
    if not isinstance(usage, dict):
        raise ValueError("Summary usage must be an object")
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(part["text"] for part in content if isinstance(part, dict)
                          and part.get("type", "text") == "text" and isinstance(part.get("text"), str))
    elif not isinstance(content, str):
        raise ValueError("Summary message content must be a string or list")
    return io.StringIO(json.dumps({"model": result.get("model"), "stop_reason": choice.get("finish_reason"),
                                  "content": [{"type": "text", "text": content}],
                                  "usage": {"input_tokens": usage.get("prompt_tokens"),
                                            "output_tokens": usage.get("completion_tokens")}}))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--helper", type=Path, required=True)
    arguments, remaining = parser.parse_known_args()
    helper = arguments.helper.resolve(strict=True)
    opener = urllib.request.urlopen
    urllib.request.urlopen = lambda request, *values, **options: summary_open(request, opener, *values, **options)
    sys.argv = [str(helper), *remaining]
    runpy.run_path(str(helper), run_name="__main__")


if __name__ == "__main__":
    main()
