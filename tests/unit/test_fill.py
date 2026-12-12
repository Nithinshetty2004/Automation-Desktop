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

    def test_party_and_property_add_verify_dom_only_and_all_three_saves_enforce_http_200(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from automation_engine import forms

        events = []

        class _StubLoc:
            def __init__(self, *, val="", count_val=1, text=""):
                self._val = val
                self._count = count_val
                self._text = text

            def wait_for(self, state=None, timeout=None):
                return None

            def scroll_into_view_if_needed(self):
                return None

            def click(self, force=False):
                return None

            def fill(self, val):
                self._val = val

            def press_sequentially(self, val, delay=0):
                self._val += val

            def press(self, _k):
                return None

            def dispatch_event(self, _ev):
                return None

            def input_value(self):
                return self._val

            def inner_text(self):
                return self._text

            def count(self):
                return self._count

            def is_checked(self):
                return True

            def evaluate(self, _js):
                return self._val

            @property
            def first(self):
                return self

        class _BtnLoc(_StubLoc):
            def __init__(self, on_click):
                super().__init__(count_val=1)
                self._on_click = on_click

            def click(self, force=False):
                self._on_click()

        class _DomAndSavePage:
            def __init__(self):
                self.listeners = {}
                self.party_rows = []
                self.prop_rows = []
                self.next_post = None
                self.fields = {
                    "#party_name": _StubLoc(val="Ram"),
                    "#party_relation_name": _StubLoc(val="Shyam"),
                    "#volume_edit_district": _StubLoc(text="Purnea"),
                    "#volume_edit_sro": _StubLoc(text="Purnea Sadar"),
                    "#prop_sro": _StubLoc(val="Purnea Sadar"),
                    "#prop_circle": _StubLoc(val="Krityanand Nagar"),
                    "#prop_circle_id": _StubLoc(val="C-101", count_val=1),
                }
                self.btn_add_party = _BtnLoc(lambda: self._add_party_dom())
                self.btn_add_prop = _BtnLoc(lambda: self._add_prop_dom())
                self.btn_party_save = _BtnLoc(lambda: events.append("party_save_click"))
                self.btn_prop_save = _BtnLoc(lambda: events.append("prop_save_click"))

            def _add_party_dom(self):
                events.append("party_add_dom")
                self.party_rows.append(self.fields["#party_name"].input_value())

            def _add_prop_dom(self):
                events.append("prop_add_dom")
                self.prop_rows.append(("22", "45"))

            def on(self, ev, fn):
                self.listeners.setdefault(ev, []).append(fn)

            def remove_listener(self, ev, fn):
                if ev in self.listeners and fn in self.listeners[ev]:
                    self.listeners[ev].remove(fn)

            def wait_for_timeout(self, _ms):
                return None

            def wait_for_function(self, js, arg=None, timeout=None):
                events.append(("wait_for_function", arg))
                return True

            def evaluate(self, js, arg=None):
                if arg == fill.PARTY_ROWS:
                    return len(self.party_rows)
                if arg == fill.PROPERTY_ROWS:
                    return len(self.prop_rows)
                if arg == "#party_type":
                    return "Executant"
                return ""

            def locator(self, sel, **_kw):
                if sel == "#createbtn":
                    return self.btn_add_party
                if sel == "#createpropbtn":
                    return self.btn_add_prop
                if "#nav-profile" in sel and "button" in sel:
                    self.next_post = ("https://portal/meta-data/party/save", 200)
                    return self.btn_party_save
                if "#nav-property" in sel and "button" in sel:
                    self.next_post = ("https://portal/meta-data/property/save", 200)
                    return self.btn_prop_save
                return self.fields.get(sel, _StubLoc())

            @contextmanager
            def expect_response(self, predicate, timeout=None):
                # Strict guard: MUST NOT be called when clicking #createbtn or #createpropbtn!
                if self.next_post is None:
                    raise AssertionError("expect_response was unexpectedly invoked during DOM-only Add")
                url, status = self.next_post
                self.next_post = None
                holder = SimpleNamespace(value=None)
                yield holder
                resp = SimpleNamespace(url=url, status=status, request=SimpleNamespace(method="POST"))
                assert predicate(resp)
                holder.value = resp
                for fn in list(self.listeners.get("response", [])):
                    fn(resp)

        page = _DomAndSavePage()
        act = forms.Activity(page)
        act.start()
        try:
            with (
                mock.patch.object(fill, "open_tab"),
                mock.patch.object(fill, "choose_option"),
                mock.patch.object(fill, "fill_field"),
                mock.patch.object(fill, "fill_property_input"),
                mock.patch.object(fill, "_pick_circle_and_village"),
                mock.patch.object(fill, "_fill_khata_field", return_value="22"),
                mock.patch.object(fill, "_fill_khasra_field", return_value="45"),
                mock.patch.object(fill, "log"),
                mock.patch.object(forms, "log"),
            ):
                fill._fill_party(
                    page,
                    act,
                    {"parties": [{"party_type": "Executant", "name": "Ram", "relation_name": "Shyam"}]},
                )
                fill._fill_property(
                    page,
                    act,
                    {"properties": [{"thana_no": "341", "khata_no": "22", "khasra_no": "45", "candidates": []}]},
                )
        finally:
            act.stop()

        self.assertIn("party_add_dom", events)
        self.assertIn("party_save_click", events)
        self.assertIn("prop_add_dom", events)
        self.assertIn("prop_save_click", events)

        # Non-200 HTTP response (e.g. 201 or 302) must fail click_and_confirm_write
        bad_page = _DomAndSavePage()
        bad_page.next_post = ("https://portal/meta-data/party/save", 302)
        bad_act = forms.Activity(bad_page)
        with mock.patch.object(forms, "log"):
            with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
                forms.click_and_confirm_write(bad_page, bad_act, lambda: None, "Party Save")


if __name__ == "__main__":
    unittest.main(verbosity=2)
