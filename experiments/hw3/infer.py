"""Optional fresh LLM inference. Replay with evaluate.py uses no service."""

import argparse
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from corpus import SPLITS, batches, digest

MODEL = "gpt-6.2-sol"
TIMEOUT = 120


def fresh_call(prompt, cli, version):
    with tempfile.TemporaryDirectory() as work:
        cmd = [
            cli,
            "exec",
            "--ignore-user-config",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "-C",
            work,
            "-m",
            MODEL,
            "-c",
            'model_reasoning_effort="low"',
            "-c",
            "features.shell_tool=false",
            "-c",
            "features.apply_patch=false",
            "-c",
            "features.multi_agent=false",
            "-c",
            'web_search="disabled"',
            "-c",
            "project_doc_max_bytes=0",
            "--json",
            "-",
        ]
        started = time.monotonic()
        receipt = {
            "prompt_sha256": digest(prompt.encode()),
            "model": MODEL,
            "cli": version,
            "usage": None,
            "answer": None,
            "status": "provider_error",
        }
        try:
            call = subprocess.run(
                cmd, input=prompt, capture_output=True, text=True, timeout=TIMEOUT
            )
            messages = []
            for line in call.stdout.splitlines():
                event = json.loads(line)
                item = event.get("item", {})
                if item.get("type") in {
                    "command_execution",
                    "tool_call",
                    "mcp_tool_call",
                    "web_search",
                    "file_change",
                }:
                    raise ValueError("Tools are outside the frozen protocol")
                if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                    messages.append(item["text"])
                if event.get("type") == "turn.completed":
                    receipt["usage"] = event.get("usage")
            if call.returncode == 0 and messages and receipt["usage"] is not None:
                receipt.update(status="ok", answer=messages[-1])
        except subprocess.TimeoutExpired:
            receipt["status"] = "timeout"
        receipt["seconds"] = round(time.monotonic() - started, 3)
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("split", choices=SPLITS)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    cli = shutil.which("codex")
    if not cli:
        parser.error("Fresh inference requires an authenticated Codex CLI")
    version = subprocess.check_output([cli, "--version"], text=True).strip()
    for name, prompt, _ in batches(args.split):
        path = args.out / f"{name}.json"
        if path.exists():
            raise FileExistsError(f"Receipt already exists: {path}")
        receipt = fresh_call(prompt, cli, version)
        with path.open("x") as out:
            out.write(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
        print(name, receipt["status"], receipt["seconds"], flush=True)


if __name__ == "__main__":
    main()
