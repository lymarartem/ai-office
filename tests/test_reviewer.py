"""Второй взгляд на готовый PR."""
import pytest

from office import reviewer
from office.reviewer import Review, as_message, parse, prompt


def test_notes_are_taken_only_in_the_agreed_form():
    """Свободный текст замечанием не считается: иначе рассуждения уедут владельцу."""
    review = parse("Я посмотрел код, он мне в целом нравится.\n"
                   "ЗАМЕЧАНИЕ: parse.js — пустой ввод уронит разбор\n"
                   "Ещё я подумал про производительность.\n"
                   "ВЕРДИКТ: стоит посмотреть")
    assert review.notes == ["parse.js — пустой ввод уронит разбор"]
    assert review.verdict == "стоит посмотреть"


def test_the_same_note_twice_is_one_note():
    """Агент повторяется, когда не уверен. Владельцу это читать дважды незачем."""
    review = parse("ЗАМЕЧАНИЕ: a.js — течёт\nЗАМЕЧАНИЕ: A.JS — ТЕЧЁТ\nВЕРДИКТ: смотреть")
    assert len(review.notes) == 1


def test_an_endless_list_is_cut_and_said_so():
    """Полсотни замечаний — не ревью: важное утонет среди придирок."""
    text = "\n".join(f"ЗАМЕЧАНИЕ: f{i}.js — беда {i}" for i in range(30))
    review = parse(text + "\nВЕРДИКТ: плохо")
    assert len(review.notes) == reviewer.MAX_NOTES
    assert str(reviewer.MAX_NOTES) in review.verdict, "обрезали молча"


def test_no_notes_means_clean():
    review = parse("ВЕРДИКТ: чисто")
    assert review.clean and "замечаний нет" in as_message(review)


def test_the_message_says_it_does_not_block():
    """Ревьюер кладёт мнение рядом с кнопкой, а не отбирает её у владельца."""
    said = as_message(parse("ЗАМЕЧАНИЕ: a.js — течёт\nВЕРДИКТ: смотреть"))
    assert "решение за тобой" in said
    assert "1 замечание" in said, "число и слово не согласованы"


@pytest.mark.parametrize("n, word", [(1, "замечание"), (2, "замечания"),
                                     (5, "замечаний"), (11, "замечаний"),
                                     (21, "замечание")])
def test_the_count_and_the_word_agree(n, word):
    review = Review(notes=[f"f{i}.js — беда" for i in range(n)], verdict="смотреть")
    assert f"{n} {word}" in as_message(review)


def test_the_prompt_carries_the_task_and_the_diff():
    """Ревьюер судит по задаче и изменениям — без них он оценивает код вообще."""
    p = prompt("Разбор CSV", "Нужны кавычки и переносы", ["parse.js"], "+ function parse()")
    assert "Разбор CSV" in p and "кавычки" in p
    assert "parse.js" in p and "+ function parse()" in p
    assert "Ничего не меняй" in p


def test_the_reviewer_gets_reading_tools_only():
    """Правка от того, кто смотрит, — уже не второй взгляд, а продолжение первого."""
    assert set(reviewer.REVIEW_TOOLS) == {"Read", "Glob", "Grep"}
    assert not {"Edit", "Write", "Bash"} & set(reviewer.REVIEW_TOOLS)
