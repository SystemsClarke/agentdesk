"""Rewrites tools.json, formatting_help.md and question_help.md from the Rust source, the one place the tool texts are edited.

Run it after changing src/tools_gen.rs, FORMATTING_HELP (src/tools.rs) or HELP (src/kinds.rs). tests/test_board_server.py fails until you do.
"""
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src"
NAMES = ("tools.json", "formatting_help.md", "question_help.md")


def texts():
    gen = (SRC / "tools_gen.rs").read_text(encoding="utf-8")
    raw = r'r####"(.*?)"####'
    tools = [{"name": n, "description": d, "inputSchema": json.loads(s)}
             for n, d, s in re.findall(r'\(\s*"(\w+)",\s*' + raw + r",\s*" + raw + r",\s*\)", gen, re.S)]
    instructions = re.search(r"INSTRUCTIONS: &str = " + raw, gen, re.S)[1]
    formatting = re.search(r'FORMATTING_HELP: &str = r##"(.*?)"##;', (SRC / "tools.rs").read_text(encoding="utf-8"), re.S)[1]
    question = re.search(r'pub const HELP: &str = r#"(.*?)"#;', (SRC / "kinds.rs").read_text(encoding="utf-8"), re.S)[1]
    return json.dumps({"instructions": instructions, "tools": tools}, indent=1, ensure_ascii=False) + "\n", formatting + "\n", question.rstrip("\n") + "\n"


if __name__ == "__main__":
    for name, text in zip(NAMES, texts()):
        (HERE / name).write_text(text, encoding="utf-8", newline="\n")
