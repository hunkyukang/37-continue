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
    payload = json.loads(request.data)
    payload["thinking"] = {"type": "enabled"}
    payload["reasoning_effort"] = "low"
    converted = urllib.request.Request("https://api.z.ai/api/coding/paas/v4/chat/completions",
                                       data=json.dumps(payload).encode("utf-8"),
                                       headers={"Content-Type": "application/json",
                                                "Authorization": request.get_header("Authorization")})
    with opener(converted, *arguments, **options) as response:
        result = json.load(response)
    choice = result.get("choices", [{}])[0]
    message = choice.get("message", {})
    usage = result.get("usage", {})
    return io.StringIO(json.dumps({"model": result.get("model"), "stop_reason": choice.get("finish_reason"),
                                  "content": [{"type": "text", "text": message.get("content") or ""}],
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
