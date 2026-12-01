from dataclasses import dataclass
import re
import unicodedata


@dataclass
class ParsedCommand:
    name: str
    args: list[str]


def parse_command(text: str) -> ParsedCommand | None:
    raw = unicodedata.normalize("NFKC", text)
    raw = raw.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    raw = raw.strip().replace("！", "!")
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    # Only "!"-prefixed messages are commands. Ordinary chat that happens to start
    # with a command word ("그림 잘 그렸네", "이미지 고양이") must not trigger one.
    if not raw.startswith("!"):
        return None
    raw = re.sub(r"^!\s+", "!", raw)
    parts = raw.split()
    if not parts:
        return None
    cmd = re.sub(r"[^\w!가-힣]", "", parts[0])
    return ParsedCommand(name=cmd, args=parts[1:])
