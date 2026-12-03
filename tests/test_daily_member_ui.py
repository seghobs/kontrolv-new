"""Real browser, synthetic rows, all requests intercepted; no Instagram or DM."""
import json
from pathlib import Path
import unittest
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sync_playwright, 'Playwright is optional')
class DailyMemberUITests(unittest.TestCase):
    def test_completed_and_missing_buttons_share_existing_dialog_without_auto_requests(self):
        with sync_playwright() as runtime:
            try:
                browser = runtime.chromium.launch(channel='chrome', headless=True)
            except Exception:
                self.skipTest('Chrome is unavailable')
            try:
                for width in (390, 1440):
                    page = browser.new_page(viewport={'width':width,'height':900})
                    calls = []; errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    html = '''<!doctype html><meta charset="utf-8"><style>
                    body{background:#130f0b;color:#eadbcb;font:14px sans-serif;margin:20px}
                    li{padding:12px;list-style:none;border:1px solid #58412b;margin:8px 0}
                    ul{padding:0}.d-flex{display:flex;align-items:center;justify-content:space-between}
                    .username-text{min-width:0;overflow-wrap:anywhere}.comment-preview-inline{display:block}
                    </style><h2>Yorum Yazanlar</h2><ul id="completedList"><li data-username="alice"><div class="d-flex"><span class="username-text"><strong>alice</strong><span class="comment-preview-inline">Çok güzel 🌸</span></span><span class="badge">Kopya Yorum</span><span class="badge">Format Dışı</span></div></li></ul>
                    <h2>Eksikler</h2><ul class="eksikler-list"><li data-username="bob">bob</li></ul>
                    <script>window.postCode='synthetic';window.resultThreadId='123';</script>'''
                    def serve(route):
                        if route.request.method == 'POST':
                            calls.append(json.loads(route.request.post_data))
                            route.fulfill(status=400,json={'success':False,'error':'Synthetic validation'})
                        else:
                            route.fulfill(body=html,content_type='text/html')
                    page.route('**/*',serve)
                    page.goto('https://ui.test/')
                    page.add_style_tag(content=(ROOT/'static/css/member_analysis.css').read_text(encoding='utf-8'))
                    page.add_script_tag(content=(ROOT/'static/js/member_analysis.js').read_text(encoding='utf-8'))
                    self.assertEqual(page.locator('.member-analyze-button').count(),2)
                    self.assertEqual(calls,[])
                    button=page.locator('#completedList .member-analyze-button')
                    bounds=button.bounding_box();self.assertGreaterEqual(bounds['x'],0)
                    self.assertLessEqual(bounds['x']+bounds['width'],width)
                    badge=page.locator('.completed-member-actions .badge').last.bounding_box()
                    self.assertTrue(bounds['x'] >= badge['x']+badge['width']+9 or bounds['y'] >= badge['y']+badge['height']+9)
                    self.assertIn('Çok güzel',page.locator('#completedList').inner_text())
                    button.click()
                    self.assertEqual(page.locator('.daily-member .member-name').inner_text(),'@alice')
                    self.assertEqual(calls,[])
                    page.locator('.member-dialog button[type=submit]').click()
                    page.wait_for_function("document.querySelector('.member-error').textContent === 'Synthetic validation'")
                    self.assertEqual(len(calls),1);self.assertEqual(calls[0]['username'],'alice')
                    self.assertFalse(errors,errors)
                    page.close()
            finally:
                browser.close()
