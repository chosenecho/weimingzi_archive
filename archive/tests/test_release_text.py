import unittest
from unittest.mock import patch

import github_release as gh


class ReleaseText(unittest.TestCase):
    def test_platform_names(self):
        raw = "YouTube · @channel-one | 账号：@example | @org/team"
        clean = gh.release_text(raw)
        self.assertEqual(clean, "YouTube · channel-one | 账号：example | org/team")
        self.assertEqual(gh.release_text(clean), clean)

    def test_preserve_links_mail_and_code(self):
        raw = "https://youtube.com/@channel a+b@example.org `@sample`"
        self.assertEqual(gh.release_text(raw), raw)
        self.assertEqual(gh.release_text("[@alice](https://youtube.com/@alice)"),
                         "[alice](https://youtube.com/@alice)")

    def test_reject_unsafe_draft_before_publication(self):
        for html in (None, "", '<a class="user-mention notranslate">name</a>',
                     '<a class="team-mention">team</a>', '<a data-hovercard-type="user">x</a>'):
            draft = dict(id=1, draft=True, tag_name="batch", body_html=html)
            with patch.object(gh, "_request", return_value=draft) as request:
                with self.assertRaises(ValueError):
                    gh.GitHub("owner/repo").publish(1, "batch")
                self.assertEqual(request.call_count, 1)
                self.assertEqual(request.call_args.args[0], "GET")

    def test_publish_checked_draft(self):
        draft = dict(id=1, draft=True, tag_name="batch", body_html="<p>频道</p>")
        published = dict(draft, draft=False, prerelease=False)
        with patch.object(gh, "_request", side_effect=[draft, published]) as request:
            gh.GitHub("owner/repo").publish(1, "batch", latest=False)
            self.assertEqual(request.call_args.kwargs["payload"]["make_latest"], "false")
