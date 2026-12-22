"""Aliyun Beijing transport. The only provider adapter in the comparison."""

import base64
import json
import re
import uuid
from contextlib import asynccontextmanager

import httpx
import websockets

from .policy import ASR, EXPERT, OMNI, TTS


class ProviderError(Exception):
    def __init__(self, code):
        self.code = code if re.fullmatch(r"[a-zA-Z0-9_.-]{1,54}", str(code)) else "redacted"


async def send(ws, kind, **data):
    await ws.send(
        json.dumps(
            {"type": kind, "event_id": "evt_" + uuid.uuid4().hex, **data}, ensure_ascii=False
        )
    )


async def receive(ws):
    evt = json.loads(await ws.recv())
    if evt["type"] == "error":
        raise ProviderError(evt["error"].get("code", "error"))
    return evt


class Beijing:
    def __init__(self, host, token):
        if not re.fullmatch(
            r"ws-[a-z0-9]+\.cn-beijing\.maas\.aliyuncs\.com", host
        ) or not token.startswith("st-"):
            raise ValueError("provider lease")
        self.host = host
        self.headers = {"Authorization": "Bearer " + token}

    @asynccontextmanager
    async def realtime(self, model, config):
        if model not in (OMNI, ASR, TTS):
            raise ValueError("unknown model")
        async with websockets.connect(
            f"wss://{self.host}/api-ws/v1/realtime?model={model}",
            additional_headers=self.headers,
            proxy=None,
            compression=None,
            open_timeout=10,
            close_timeout=1,
        ) as ws:
            if (await receive(ws))["type"] != "session.created":
                raise ProviderError("session_start")
            await send(ws, "session.update", session=config)
            while (await receive(ws))["type"] != "session.updated":
                pass
            yield ws

    async def expert(self, messages, result, *, max_tokens=240):
        payload = dict(
            model=EXPERT,
            messages=messages,
            max_tokens=max_tokens,
            enable_thinking=False,
            stream=True,
            stream_options={"include_usage": True},
            temperature=0.1,
        )
        length = 0
        async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
            async with client.stream(
                "POST",
                f"https://{self.host}/compatible-mode/v1/chat/completions",
                headers=self.headers,
                json=payload,
            ) as r:
                if r.status_code != 200:
                    raise ProviderError("expert_http_" + str(r.status_code))
                async for line in r.aiter_lines():
                    if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                        continue
                    item = json.loads(line[5:])
                    if item.get("model") != EXPERT:
                        raise ProviderError("unexpected_model")
                    if item.get("usage"):
                        result["expert_usage"] = item["usage"]
                    if item.get("choices"):
                        first = item["choices"][0]
                        if first.get("finish_reason") not in (None, "stop"):
                            raise ProviderError("incomplete_expert")
                        text = first["delta"].get("content")
                        if text:
                            length += len(text)
                            if length > 300:
                                raise ProviderError("expert_limit")
                            yield text
        if not length or not result.get("expert_usage"):
            raise ProviderError("missing_expert_receipt")

    def listen(self, wav):
        # Offline audit only. Never include reference, displayed answer, or synthetic question.
        if len(wav) > 48000 * 45 + 256:
            raise ValueError("audit clip size")
        data = "data:audio/wav;base64," + base64.b64encode(wav).decode()
        with httpx.Client(timeout=28, trust_env=False, follow_redirects=False) as client:
            r = client.post(
                f"https://{self.host}/compatible-mode/v1/chat/completions",
                headers=self.headers,
                json={
                    "model": "qwen3-asr-flash",
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "input_audio", "input_audio": {"data": data}}],
                        }
                    ],
                    "asr_options": {"enable_itn": True},
                },
            )
            if r.status_code != 200:
                raise ProviderError("listen_http_" + str(r.status_code))
            obj = r.json()
            return {"text": obj["choices"][0]["message"]["content"], "usage": obj.get("usage")}
