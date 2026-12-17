"""В текстах для ученика нет обращения на «вы»."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FORMAL = re.compile(
    r"(?i)(?<![а-яё])("
    r"вы|вас|вам|вами|ваш\w*|"
    r"выберите|нажмите|откройте|поставьте|повторите|сохраните|напишите|"
    r"добавьте|сократите|подтвердите|запросите|уберите|обновите|начните|"
    r"вставьте|пришлите|оставьте|исправьте|укажите|сверьте|введите|"
    r"скопируйте|возьмите|измените|попробуйте|скажите|подождите|отметьте|"
    r"разрешите|войдите|закройте|поправьте|дописывайте|отправьте"
    r")(?![а-яё])"
)
STRING = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`')


def student_strings(text: str) -> list[tuple[int, str]]:
    found = []
    skip = False
    for number, line in enumerate(text.splitlines(), 1):
        if "_STOP = {" in line:
            skip = True
        if skip:
            if line.strip() == "}":
                skip = False
            continue
        for match in STRING.finditer(line):
            found.append((number, match.group(0)))
    return found


class AddressTests(unittest.TestCase):
    def test_student_texts_use_ty(self):
        roots = [ROOT / "core" / "uchenik", ROOT / "ui", ROOT / "src-tauri" / "src"]
        bad = []
        for root in roots:
            for path in root.rglob("*"):
                if path.suffix not in {".py", ".js", ".html", ".rs"}:
                    continue
                if "vendor" in path.parts:
                    continue
                for number, literal in student_strings(path.read_text(encoding="utf-8")):
                    if FORMAL.search(literal):
                        bad.append(f"{path.relative_to(ROOT)}:{number}:{literal[:160]}")
        self.assertEqual(bad, [], "\n".join(bad[:30]))


if __name__ == "__main__":
    unittest.main()
