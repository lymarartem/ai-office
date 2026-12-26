"""Утвердить концепцию клиента: записать SHA-256 его DESIGN.md в DESIGN.lock.

Запускает владелец, когда он и заказчик согласились с концепцией:
    python tools/design_lock.py <папка сайта>
Дальше агент DESIGN.md и DESIGN.lock менять не может: проверка сайта увидит
расхождение хеша, а шлюз пометит правку DESIGN.lock. Новую версию договора
утверждают тем же вызовом, осознанно.
"""
import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "office"))
from design import CONCEPT_FIELDS, DESIGN_FILE, LOCK_FILE, concept, design_hash  # noqa: E402


def lock(root: Path, today: datetime.date | None = None) -> str:
    design = root / DESIGN_FILE
    if not design.is_file():
        raise SystemExit(f"нет {DESIGN_FILE} в {root}")
    text = design.read_text(encoding="utf-8", errors="ignore")
    missing = [f for f in CONCEPT_FIELDS if f not in concept(text)]
    if missing:
        raise SystemExit("концепция не заполнена, утверждать нечего: " + ", ".join(missing))
    digest = design_hash(text)
    day = (today or datetime.date.today()).isoformat()
    (root / LOCK_FILE).write_text(
        f"{digest}\n# утверждено владельцем {day}; меняется только вызовом "
        f"tools/design_lock.py\n", encoding="utf-8")
    return digest


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    print(lock(Path(sys.argv[1])))
