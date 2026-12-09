import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# Stub playwright/browser/login/navigation/Forms dependencies only if needed
stubs = {m: mock.MagicMock() for m in ("playwright", "playwright.sync_api")}
with mock.patch.dict(sys.modules, stubs):
    from automation_engine import fill  # noqa: E402


class FakeLocator:
    """Simulates portal input that clears comma-separated values containing spaces on Tab."""

    def __init__(self, reject_spaces=True):
        self.value = ""
        self.reject_spaces = reject_spaces

    def fill(self, text):
        self.value = str(text)

    def press_sequentially(self, text, delay=0):
        self.value += str(text)

    def press(self, key):
        if key == "Tab" and self.reject_spaces and " " in self.value:
            self.value = ""

    def input_value(self):
        return self.value


class FakePage:
    def __init__(self, locators):
        self._locators = locators

    def locator(self, selector):
        return self._locators[selector]

    def wait_for_timeout(self, ms):
        pass


class FillPropertyTests(unittest.TestCase):
    def test_page_conflict_retry_reopens_index_tab_with_shifted_values(self):
        page = object()
        act = mock.Mock()
        values = {
            "presentation_date": "01-01-1976",
            "registration_date": "02-01-1976",
            "page_from": "4",
            "page_to": "5",
        }
        open_tab = mock.Mock()
        fill_field = mock.Mock()
        click_save = mock.Mock(
            side_effect=[
                RuntimeError("Index Save failed. Alerts: ['already been assigned']"),
                None,
            ]
        )

        with (
            mock.patch.object(fill, "open_tab", open_tab),
            mock.patch.object(fill, "fill_date"),
            mock.patch.object(fill, "_select_instrument"),
            mock.patch.object(fill, "fill_field", fill_field),
            mock.patch.object(fill, "click_save", click_save),
            mock.patch.object(fill, "log"),
        ):
            fill._fill_index(
                page,
                act,
                values,
                on_pages_conflict=lambda _start, _end: ("6", "7"),
            )

        self.assertEqual(open_tab.call_count, 2)
        self.assertEqual(
            [call.args[2] for call in fill_field.call_args_list],
            ["4", "5", "6", "7"],
        )
        self.assertEqual(click_save.call_count, 2)

    def test_fill_khata_retries_compact_without_spaces(self):
        khata_loc = FakeLocator(reject_spaces=True)
        khasra_loc = FakeLocator(reject_spaces=True)
        page = FakePage({"#khata_no": khata_loc, "#khasra_no": khasra_loc})

        with mock.patch.object(fill, "log"):
            got_khata = fill._fill_khata_field(page, "22, 106")
            got_khasra = fill._fill_khasra_field(page, "322, 324, 320, 323")

        self.assertEqual(got_khata, "22,106")
        self.assertEqual(got_khasra, "322,324,320,323")

    def test_group_properties_normalizes_comma_separated_khata(self):
        props = [
            {"thana_no": "84", "khata_no": "22, 106", "khasra_no": "322, 324", "candidates": []},
            {"thana_no": "84", "khata_no": "22,106", "khasra_no": "320, 323", "candidates": []},
        ]
        grouped = fill._group_properties(props)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["khata_no"], "22,106")
        self.assertEqual(grouped[0]["khasra_no"], "322,324,320,323")


if __name__ == "__main__":
    unittest.main(verbosity=2)
