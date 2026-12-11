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


class EventDrivenFillAndExpectResponseTests(unittest.TestCase):
    def test_click_save_and_submit_deed_verify_http_200_via_expect_response(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from automation_engine import forms

        class _Loc:
            def __init__(self, visible=True, count_val=1):
                self._visible = visible
                self._count = count_val
                self.clicks = 0

            def wait_for(self, state=None, timeout=None):
                return None

            def count(self):
                return self._count

            def click(self):
                self.clicks += 1

            @property
            def first(self):
                return self

        class _ExpectPage:
            def __init__(self, url_to_emit, status_code, dialog_msg):
                self.url_to_emit = url_to_emit
                self.status_code = status_code
                self.dialog_msg = dialog_msg
                self.listeners = {}
                self.btn = _Loc(visible=True, count_val=1)
                self.expect_predicates = []

            def on(self, ev, fn):
                self.listeners.setdefault(ev, []).append(fn)

            def remove_listener(self, ev, fn):
                if ev in self.listeners and fn in self.listeners[ev]:
                    self.listeners[ev].remove(fn)

            def locator(self, sel, **_kw):
                return self.btn

            def wait_for_timeout(self, _ms):
                return None

            @contextmanager
            def expect_response(self, predicate, timeout=None):
                holder = SimpleNamespace(value=None)
                yield holder
                resp = SimpleNamespace(
                    url=self.url_to_emit,
                    status=self.status_code,
                    request=SimpleNamespace(method="POST"),
                )
                assert predicate(resp), f"Predicate did not match {resp.url}"
                self.expect_predicates.append(resp.url)
                holder.value = resp
                for fn in list(self.listeners.get("response", [])):
                    fn(resp)
                if self.dialog_msg:
                    dlg = SimpleNamespace(message=self.dialog_msg)
                    for fn in list(self.listeners.get("dialog", [])):
                        fn(dlg)

        # 1) Index Save -> POST .../meta-data/v1/request/save 200 OK + alert
        p_save = _ExpectPage("https://portal/meta-data/v1/request/save", 200, "Data saved successfully!")
        act = forms.Activity(p_save)
        act.start()
        try:
            with mock.patch.object(forms, "log"):
                forms.click_save(p_save, act, "Index Save", url_part="meta-data/v1/request/save")
        finally:
            act.stop()
        self.assertEqual(p_save.btn.clicks, 1)
        self.assertEqual(p_save.expect_predicates, ["https://portal/meta-data/v1/request/save"])

        # 2) Final Submit -> POST .../meta-data/v1/request/create 200 OK + created successfully + Search Index
        p_sub = _ExpectPage(
            "https://portal/meta-data/v1/request/create",
            200,
            "Meta Data has been created successfully!",
        )
        with mock.patch.object(fill, "log"), mock.patch.object(forms, "log"):
            fill.submit_deed(p_sub)
        self.assertEqual(p_sub.btn.clicks, 1)
        self.assertEqual(p_sub.expect_predicates, ["https://portal/meta-data/v1/request/create"])

    def test_village_lookup_waits_for_listv2_200_and_select_instrument_skips_networkidle(self):
        from contextlib import contextmanager
        from types import SimpleNamespace

        class _SugList:
            def __init__(self, texts):
                self._texts = texts

            def count(self):
                return len(self._texts)

            def evaluate(self, _js):
                return None

            def all_inner_texts(self):
                return list(self._texts)

            def nth(self, idx):
                parent = self

                class _Item:
                    def click(self, force=False):
                        return None

                return _Item()

        class _VillagePage:
            def __init__(self):
                self.value = ""
                self.listv2_checked = False
                self.inp = mock.Mock()
                self.inp.input_value.return_value = "Banaili (341)"
                self.items = _SugList(["Banaili (341)"])

            def locator(self, sel, **_kw):
                if sel == "#prop_village":
                    return self.inp
                if sel == "#prop_village_suggestions li":
                    return self.items
                return self.items

            def wait_for_timeout(self, _ms):
                return None

            @contextmanager
            def expect_response(self, predicate, timeout=None):
                holder = SimpleNamespace(value=None)
                yield holder
                resp = SimpleNamespace(
                    url="https://portal/user/v2/village/listv2",
                    status=200,
                    request=SimpleNamespace(method="POST"),
                )
                assert predicate(resp)
                self.listv2_checked = True
                holder.value = resp

        v_page = _VillagePage()
        with mock.patch.object(fill, "log"):
            picked = fill._try_village(v_page, "341", ["Banaili"])
        self.assertEqual(picked, "Banaili (341)")
        self.assertTrue(v_page.listv2_checked)

        inst_page = mock.MagicMock()
        inst_page.evaluate.side_effect = ["Sale / Conveyance", "Sale"]
        with mock.patch.object(fill, "choose_option"), mock.patch.object(fill, "log"):
            fill._select_instrument(inst_page)
        inst_page.wait_for_load_state.assert_not_called()
        inst_page.wait_for_function.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
