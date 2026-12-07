"""What Desktop said when it refused a project, matched to the model's own names.

The OCR itself runs only on Windows with a real dialog image (verified by hand, DEVLOG
2026-12-07); here, the text it returned then, and the misreadings it made before the image was
enlarged and inverted.
"""

from __future__ import annotations

from t2pbi.desktop.refusal import DesktopRefusal, match_objects

_MODEL = {
    "Orders": ["Order ID", "Sales", "Cycle A", "Cycle B"],
    "Sales Data": ["Amount"],
    "Sales 2023": ["Total"],
    "Sales 2024": ["Total"],
}


def test_the_objects_desktop_names_are_found_as_the_model_spells_them():
    text = ("There's a problem with the definition content in your Power BI Project. A circular dependency "
            "was detected: Orders[Cycle B], Orders[Cycle A], Orders[Cycle B].")

    fixed, objects = match_objects(text, _MODEL)

    assert fixed == text
    assert objects == ["Orders[Cycle B]", "Orders[Cycle A]"]  # each once, in Desktop's order


def test_a_misread_letter_is_matched_to_the_one_object_it_can_be():
    # What OCR read from the dialog before it was enlarged: "Cyde B" for "Cycle B".
    fixed, objects = match_objects("A circular dependency was detected: Orders[Cyde B], Ordrs[Cycle A].", _MODEL)

    assert fixed == "A circular dependency was detected: Orders[Cycle B], Orders[Cycle A]."
    assert objects == ["Orders[Cycle B]", "Orders[Cycle A]"]


def test_quoted_tables_and_a_lost_colon_keep_the_sentence():
    fixed, objects = match_objects("was detected 'Sales Data'[Amont] and detected Orders[Sales]", _MODEL)

    assert fixed == "was detected 'Sales Data'[Amount] and detected Orders[Sales]"
    assert objects == ["'Sales Data'[Amount]", "Orders[Sales]"]


def test_a_name_that_could_be_two_objects_is_left_as_read():
    # "Sales 202" is as close to "Sales 2023" as to "Sales 2024": no guess.
    fixed, objects = match_objects("detected: Sales 202[Total], Nowhere[X].", _MODEL)

    assert fixed == "detected: Sales 202[Total], Nowhere[X]."
    assert objects == []


def test_a_refusal_without_readable_text_still_says_what_desktop_showed():
    unread = DesktopRefusal(title="Issues were found", image="refused.png")
    read = DesktopRefusal(title="Issues were found", text="A circular dependency was detected: T[A], T[B], T[A].")

    assert unread.summary == "Desktop showed 'Issues were found' (its message couldn't be read; see the image)"
    assert read.summary == "A circular dependency was detected: T[A], T[B], T[A]."
