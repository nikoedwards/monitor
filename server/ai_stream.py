"""Publish only complete, validated report cards from an Anthropic text stream."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json


publish_finding = ContextVar("publish_finding", default=None)
observe_text = ContextVar("observe_text", default=None)


def _complete_cards(text, fields):
    # Walk top-level keys using a real JSON decoder. A nested object or a
    # field name quoted inside evidence must never be treated as a report card.
    decoder = json.JSONDecoder()
    text = text.lstrip()
    if text.startswith("```"):
        text = text.partition("\n")[2].lstrip()
    if not text.startswith("{"):
        return
    pos = 1

    def skip(index):
        while index < len(text) and text[index].isspace():
            index += 1
        return index

    try:
        while True:
            key, pos = decoder.raw_decode(text, skip(pos))
            pos = skip(pos)
            if not isinstance(key, str) or text[pos:pos + 1] != ":":
                return
            pos = skip(pos + 1)
            if key in fields and text[pos:pos + 1] == "[":
                pos = skip(pos + 1)
                while text[pos:pos + 1] != "]":
                    card, pos = decoder.raw_decode(text, pos)
                    if isinstance(card, dict):
                        yield key, card
                    pos = skip(pos)
                    if text[pos:pos + 1] != ",":
                        break
                    pos = skip(pos + 1)
                if text[pos:pos + 1] != "]":
                    return
                pos += 1
            else:
                _, pos = decoder.raw_decode(text, pos)
            pos = skip(pos)
            if text[pos:pos + 1] != ",":
                return
            pos += 1
    except json.JSONDecodeError:
        return


@contextmanager
def first_grounded_card(fields, validate):
    publish = publish_finding.get()
    if publish is None:
        yield
        return

    def observe(text):
        for field, card in _complete_cards(text, fields):
            finding = validate(field, card)
            if finding:
                publish(finding)
                return True
        return False

    token = observe_text.set(observe)
    try:
        yield
    finally:
        observe_text.reset(token)


def _events(stream):
    lines = []
    for line in stream:
        if line.startswith(b"data:"):
            lines.append(line[5:].lstrip(b" ").rstrip(b"\r\n"))
        elif not line.strip() and lines:
            yield json.loads(b"\n".join(lines))
            lines.clear()
    if lines:
        yield json.loads(b"\n".join(lines))


def read_message(stream, observer):
    parts = []
    first_text_block = None
    for event in _events(stream):
        kind = event.get("type")
        if kind == "error":
            raise ValueError("Model stream returned an error")
        if kind == "message_stop":
            text = "".join(parts)
            if not text:
                raise ValueError("Model stream returned no text")
            return text
        if kind == "content_block_start" and event.get("content_block", {}).get("type") == "text" and first_text_block is None:
            first_text_block = event["index"]
            parts.append(event["content_block"].get("text", ""))
        if kind == "content_block_delta" and event.get("index") == first_text_block:
            delta = event.get("delta", {})
            if delta.get("type") == "text_delta":
                text = delta["text"]
                parts.append(text)
                if observer and "}" in text and observer("".join(parts)):
                    observer = None
    raise ValueError("Model stream ended before message_stop")
