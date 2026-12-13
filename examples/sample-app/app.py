"""An illustrative application that summarizes support tickets with a chat model.

It is written the way most applications are: the OpenAI SDK, with its endpoint, key name,
model and default headers read from a configuration file. Moving it behind the router
changes that file and nothing else (framework sections 10.1 and 13, batch 6):

    python app.py config.direct.yaml "ticket text"    # straight to a provider
    python app.py config.router.yaml "ticket text"    # through the router

Compare the two files to see the whole migration.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import yaml
from openai import OpenAI


def load_config(path: str | Path) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def client_from(config: dict, http_client=None) -> OpenAI:
    return OpenAI(
        base_url=config["base_url"],
        api_key=os.environ.get(config["api_key_env"], ""),
        default_headers=config.get("default_headers") or {},
        max_retries=config.get("max_retries", 2),
        http_client=http_client,
    )


def summarize(ticket: str, config: dict, http_client=None) -> str:
    client = client_from(config, http_client)
    response = client.chat.completions.create(
        model=config["model"],
        messages=[
            {"role": "system", "content": "Summarize the support ticket in one sentence."},
            {"role": "user", "content": ticket},
        ],
        max_tokens=config.get("max_tokens", 120),
    )
    return response.choices[0].message.content or ""


if __name__ == "__main__":
    print(summarize(sys.argv[2], load_config(sys.argv[1])))
