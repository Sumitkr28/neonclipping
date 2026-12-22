import unittest

import autopost_studio as st


class FakePage:
    """Studio edit page: navigates mid-poll once, then shows Oops for authuser=0 and the button for authuser=1."""

    def __init__(self):
        self.url, self.polls, self.urls = "", 0, []

    def send(self, method, **params):
        self.url = params["url"]
        self.urls.append(self.url)

    def eval(self, js):
        self.polls += 1
        if self.polls == 1:
            raise st.StudioError("Runtime.evaluate: Inspected target navigated or closed")
        if js == "location.href":
            return self.url
        owner = self.url.endswith("authuser=1")
        return owner if js == "READY" else not owner  # READY on the owner's page, OOPS elsewhere


class OpenVideo(unittest.TestCase):
    def test_survives_mid_navigation_errors_and_moves_to_the_owning_account(self):
        page = FakePage()
        st.open_video(page, "VID", lambda s: None, "READY")
        self.assertEqual([u[-10:] for u in page.urls], ["authuser=0", "authuser=1"])

    def test_oops_check_is_safe_before_the_body_exists(self):
        self.assertIn("document.body?.innerText", st.OOPS)


if __name__ == "__main__":
    unittest.main()


class SilentChrome(unittest.TestCase):
    def test_a_reply_that_never_comes_is_an_error_not_a_frozen_run(self):  # user, 22 Dec: the run stuck after typing
        class WS:
            def send(self, m): pass
            def settimeout(self, t): pass
            def recv(self):
                raise st.websocket_timeout("timed out")
        page = st.Page.__new__(st.Page)
        page.ws, page.n = WS(), 0
        with self.assertRaisesRegex(st.StudioError, "Runtime.evaluate: Chrome gave no reply"):
            page.send("Runtime.evaluate", expression="1")
