"""A scripted stand-in for the Anthropic client, so the loop can be tested offline."""
from __future__ import annotations

import copy
import itertools
from types import SimpleNamespace as NS

_ids = itertools.count(1)


def text(t: str):
    return NS(type="text", text=t)


def tool(name: str, **inp):
    return NS(type="tool_use", id=f"toolu_{next(_ids):04d}", name=name, input=inp)


def response(*blocks, stop_reason=None):
    if stop_reason is None:
        stop_reason = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return NS(content=list(blocks), stop_reason=stop_reason,
              usage=NS(input_tokens=100, output_tokens=20, cache_read_input_tokens=80))


class FakeClient:
    """`script` is a list of responses, or callables taking the request kwargs and returning one."""

    def __init__(self, script):
        self.script = list(script)
        self.requests: list[dict] = []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(copy.deepcopy({k: v for k, v in kwargs.items() if k != "messages"})
                             | {"messages": copy.deepcopy(kwargs["messages"])})
        if not self.script:
            raise AssertionError("FakeClient ran out of scripted responses")
        nxt = self.script.pop(0)
        return nxt(kwargs) if callable(nxt) else nxt
