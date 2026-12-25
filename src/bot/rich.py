"""Screen markup: one line per block, sent as a Telegram rich message with a plain-HTML fallback."""

import re

from aiogram.types import InputRichMessage

# Lines that are already a block of their own; every other non-empty line becomes a paragraph.
_BLOCK = re.compile(r"^\s*</?(h[1-6]|table|tr|ul|ol|li|details|summary|footer|blockquote|hr|p|pre)\b")


def to_rich(text: str) -> InputRichMessage:
    lines = (line for line in text.split("\n") if line.strip())
    return InputRichMessage(
        html="".join(line if _BLOCK.match(line) else "<p>{0}</p>".format(line) for line in lines),
        skip_entity_detection=True,
    )


def to_plain(text: str) -> str:
    """The same screen for a server or client that refuses rich messages."""
    text = re.sub(r"</t[hd]><t[hd][^>]*>", ": ", text)
    text = re.sub(r"<h[1-6]>(.*?)</h[1-6]>", r"<b>\1</b>\n", text)
    text = re.sub(r"<summary>(.*?)</summary>", r"<b>\1</b>", text)
    text = text.replace("<li>", "• ").replace("<hr/>", "")
    text = re.sub(r"</?(table|tr|td|th|ul|ol|li|details|footer|p)\b[^>]*>", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()
