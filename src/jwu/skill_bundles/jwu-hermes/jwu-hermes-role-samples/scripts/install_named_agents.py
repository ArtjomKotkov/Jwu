"""Explicitly install only Jwu's public sample definitions into a Hermes home."""

import argparse
import json
from pathlib import Path


SAMPLES = {
    "reviewer-jwu-sample": "Проверяет весь дифф по критериям задачи",
    "review-filter-sample": "Проверяет замечания, историю и якоря ревью",
    "voice-writer-sample": "Редактирует форму текста без изменения фактов",
}


def install(home: Path) -> int:
    if not home.is_absolute() or home.resolve() != home:
        raise ValueError("Укажи точный абсолютный путь профиля Hermes без ссылок")
    source = Path(__file__).resolve().parents[1] / "references"
    folder = home / "agents"
    if folder.is_symlink():
        raise ValueError("Каталог agents не должен быть ссылкой")
    folder.mkdir(exist_ok=True)
    conflict = False
    for name, description in SAMPLES.items():
        filename = f"{name}.md"
        path = folder / filename
        body = (source / filename).read_text(encoding="utf-8")
        desc = json.dumps(description, ensure_ascii=False)
        definition = f"---\nname: {name}\ndescription: {desc}\n---\n{body}".encode()
        if len(definition) > 32 * 1024:
            raise ValueError(f"{name}: определение больше 32 КиБ")
        try:
            with path.open("xb") as stream:
                stream.write(definition)
            state = "установлен"
        except FileExistsError:
            if not path.is_symlink() and path.is_file() and path.read_bytes() == definition:
                state = "без изменений"
            else:
                state = "расхождение: существующее определение не изменено"
                conflict = True
        print(f"{name}: {state}")
    return int(conflict)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-home", required=True, type=Path)
    args = parser.parse_args()
    raise SystemExit(install(args.hermes_home))
