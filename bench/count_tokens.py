"""Count a file's tokens with a real model tokenizer. Spends two tiny requests.

    python bench/count_tokens.py SKILL.md --base-url https://openrouter.ai/api/v1 \
        --model anthropic/claude-haiku-5.5

Method: send the file as the only user message with max_tokens=16 and read
``usage.prompt_tokens``; subtract the same request with a one-character
message, so the chat template and the one-character system prompt cancel out. The count is specific to the
model: tokenizers differ by 25% or more between model generations.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from codec import estimate_tokens  # noqa: E402
from transports import OpenAICompatTransport, Request  # noqa: E402


async def count(args: argparse.Namespace) -> dict:
    transport = OpenAICompatTransport(args.base_url, args.api_key_env)
    profile = {"extra_body": json.loads(args.extra_body)}
    text = Path(args.file).read_text(encoding="utf-8")

    async def prompt_tokens(content: str) -> int:
        reply = await transport.complete(Request(args.model, ".", content, 16, profile=profile))
        return reply.input_tokens

    base = await prompt_tokens("x")
    full = await prompt_tokens(text + "x")
    return {"file": args.file, "model": args.model, "tokens": full - base,
            "chars": len(text), "estimate_tokens": estimate_tokens(text)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("file")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--extra-body", default="{}")
    print(json.dumps(asyncio.run(count(parser.parse_args()))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
