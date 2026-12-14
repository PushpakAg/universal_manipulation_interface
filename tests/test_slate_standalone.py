"""
tools/slate/QR_slate.html (the one-file slate) is up to date with slate.html, qrcode.js and
slate_logic.js (rebuild: python tools/slate/build_standalone.py), loads no other file, and
has the setup screen.

python tests/test_slate_standalone.py
"""
import sys
import os
import re
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tools', 'slate'))

import build_standalone as b


def test_up_to_date():
    assert b.OUTPUT.read_text() == b.standalone_html(), \
        "QR_slate.html is out of date: python tools/slate/build_standalone.py"


def test_self_contained():
    html = b.OUTPUT.read_text()
    assert not re.search(r'<script[^>]+src=', html) and not re.search(r'<link[^>]+href=', html)
    assert 'id="setupform"' in html          # the setup screen
    assert '/* qrcode.js */' in html and '/* slate_logic.js */' in html


if __name__ == '__main__':
    test_up_to_date()
    test_self_contained()
    print('all passed')
